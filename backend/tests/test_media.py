"""Files and voice notes in chats: agent sends, WhatsApp rules, and files customers send."""

import itertools
import time

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models import Conversation, Message
from app.services import importer, media, whatsapp, workers
from app.services.webhooks import process_payload
from tests.helpers import HEADER, inbound, row, setup_mapped_form

WA = "919812345678"
PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100


@pytest.fixture
def wa(monkeypatch, tmp_path):
    """Fake WhatsApp: captures sends and uploads; files go to a temp folder."""
    monkeypatch.setattr(get_settings(), "media_dir", str(tmp_path))
    sent, uploads = [], []
    ids = itertools.count(1)
    monkeypatch.setattr(whatsapp, "send", lambda p: sent.append(p) or f"wamid.{next(ids)}")
    monkeypatch.setattr(whatsapp, "upload_media", lambda path, mime, name: uploads.append((mime, name)) or "MEDIA1")
    return sent, uploads


def drain():
    while workers.dispatch_one():
        pass


def human_chat(db, client, make_user, login, reply=True):
    """A lead whose chat an admin has taken over (with the 24-hour window open if reply=True)."""
    setup_mapped_form(db)
    importer.import_rows(db, [HEADER, row("1")], source_ref="t", triggered_by="t", force_batch=True)
    drain()
    if reply:
        process_payload(db, inbound("in1", WA, text="Hi", ts=str(int(time.time()))))
        drain()
    h = login(make_user("admin"))
    conv = db.scalar(select(Conversation))
    assert client.post(f"/api/v1/conversations/{conv.id}/takeover", json={"version": conv.version},
                       headers=h).status_code == 200
    return conv, h


def test_agent_sends_pdf_and_it_can_be_viewed(db, client, make_user, login, wa):
    sent, uploads = wa
    conv, h = human_chat(db, client, make_user, login)
    r = client.post(f"/api/v1/conversations/{conv.id}/media", headers=h,
                    files={"file": ("Price list.pdf", b"%PDF-1.4 test", "application/pdf")}, data={"caption": "Prices"})
    assert r.status_code == 201, r.text
    assert r.json()["kind"] == "document" and r.json()["media"]["name"] == "Price list.pdf"
    drain()
    doc = sent[-1]
    assert doc["type"] == "document" and doc["document"] == {"id": "MEDIA1", "caption": "Prices",
                                                             "filename": "Price list.pdf"}
    assert uploads == [("application/pdf", "Price list.pdf")]
    got = client.get(f"/api/v1/conversations/{conv.id}/media/{r.json()['id']}", headers=h)
    assert got.status_code == 200 and got.content == b"%PDF-1.4 test"


def test_png_goes_as_image_and_big_or_odd_images_as_documents(db, client, make_user, login, wa):
    sent, _ = wa
    conv, h = human_chat(db, client, make_user, login)
    r = client.post(f"/api/v1/conversations/{conv.id}/media", headers=h, files={"file": ("plan.png", PNG, "image/png")})
    assert r.json()["kind"] == "image"
    assert media.classify("image/webp", 1000) == "document"
    assert media.classify("image/png", 6 * 1024 * 1024) == "document"
    assert media.classify("video/mp4", 1000) == "video" and media.classify("audio/mpeg", 1000) == "audio"


def test_voice_note_is_converted_and_sent_as_audio(db, client, make_user, login, wa, monkeypatch):
    sent, uploads = wa

    def fake_convert(src):
        out = src.rsplit(".", 1)[0] + ".ogg"
        (media.media_dir() / out).write_bytes(b"OggS fake")
        return out
    monkeypatch.setattr(media, "to_voice_note", fake_convert)
    conv, h = human_chat(db, client, make_user, login)
    r = client.post(f"/api/v1/conversations/{conv.id}/media", headers=h, data={"voice": "true"},
                    files={"file": ("recording.webm", b"webm bytes", "audio/webm")})
    assert r.status_code == 201 and r.json()["kind"] == "voice"
    drain()
    assert sent[-1]["type"] == "audio" and sent[-1]["audio"] == {"id": "MEDIA1", "voice": True}
    assert uploads[-1] == ("audio/ogg", "voice-note.ogg")


def test_rejected_voice_note_is_resent_once_as_mp3(db, client, make_user, login, wa, monkeypatch):
    sent, uploads = wa

    def fake(ext):
        def convert(src):
            out = src.rsplit(".", 1)[0] + ext
            (media.media_dir() / out).write_bytes(b"audio")
            return out
        return convert
    monkeypatch.setattr(media, "to_voice_note", fake(".ogg"))
    monkeypatch.setattr(media, "to_mp3", fake(".mp3"))
    conv, h = human_chat(db, client, make_user, login)
    r = client.post(f"/api/v1/conversations/{conv.id}/media", headers=h, data={"voice": "true"},
                    files={"file": ("recording.webm", b"webm bytes", "audio/webm")})
    drain()
    m = db.scalar(select(Message).where(Message.kind == "voice"))
    assert m and str(m.id) == r.json()["id"]

    def fail(wamid):
        process_payload(db, {"entry": [{"changes": [{"value": {"statuses": [{
            "id": wamid, "status": "failed", "timestamp": str(int(time.time())),
            "errors": [{"code": 131053, "title": "Media upload error"}]}]}}]}]})
    fail(m.provider_message_id)
    db.refresh(m)
    assert m.status == "queued" and m.payload["media"]["mime"] == "audio/mpeg"
    drain()
    assert sent[-1]["type"] == "audio" and sent[-1]["audio"] == {"id": "MEDIA1"}     # plain audio, no voice flag
    assert uploads[-1] == ("audio/mpeg", "voice-note.mp3")
    db.refresh(m)
    fail(m.provider_message_id)                                                       # only one retry
    db.refresh(m)
    assert m.status == "failed"


def test_files_need_takeover_and_an_open_window(db, client, make_user, login, wa):
    conv, h = human_chat(db, client, make_user, login, reply=False)          # customer never replied
    r = client.post(f"/api/v1/conversations/{conv.id}/media", headers=h, files={"file": ("a.pdf", b"x", "application/pdf")})
    assert r.status_code == 409 and r.json()["code"] == "window_closed"
    client.post(f"/api/v1/conversations/{conv.id}/resume-bot", json={"version": conv.version + 1}, headers=h)
    db.refresh(conv)
    r = client.post(f"/api/v1/conversations/{conv.id}/media", headers=h, files={"file": ("a.pdf", b"x", "application/pdf")})
    assert r.status_code == 409 and r.json()["code"] == "bot_mode"


def test_customer_photo_is_shown_and_not_taken_as_an_answer(db, client, make_user, login, wa, monkeypatch):
    sent, _ = wa
    monkeypatch.setattr(whatsapp, "download_media", lambda media_id: (PNG, "image/png"))
    setup_mapped_form(db)
    importer.import_rows(db, [HEADER, row("1")], source_ref="t", triggered_by="t", force_batch=True)
    drain()
    photo = {"from": WA, "id": "wamid.photo", "timestamp": str(int(time.time())), "type": "image",
             "image": {"id": "MID9", "mime_type": "image/png", "caption": ""}}
    process_payload(db, {"entry": [{"changes": [{"value": {"messages": [photo]}}]}]})
    drain()
    m = db.scalar(select(Message).where(Message.provider_message_id == "wamid.photo"))
    assert m.kind == "image" and m.body == "📷 Photo" and m.payload["media"]["id"] == "MID9"
    conv = db.scalar(select(Conversation))
    assert conv.state in ("template_sent", "asking")                       # a photo is not an answer
    h = login(make_user("admin"))
    got = client.get(f"/api/v1/conversations/{conv.id}/media/{m.id}", headers=h)
    assert got.status_code == 200 and got.content == PNG                   # downloaded once, then kept
    db.refresh(m)
    assert m.payload["media"]["file"]
    msgs = client.get(f"/api/v1/conversations/{conv.id}/messages", headers=h).json()["messages"]
    assert any(x["media"] and x["media"]["mime"] == "image/png" for x in msgs)
