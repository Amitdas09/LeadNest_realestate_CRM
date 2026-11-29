import mimetypes
import uuid

from fastapi import APIRouter, Depends, File, Form, Query, UploadFile
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.api.access import get_lead, is_manager, scope_leads, users_by_id
from app.api.deps import get_current_user
from app.api.serializers import conversation_out, lead_summary, message_out
from app.core.db import get_db
from app.core.errors import ApiError
from app.models import Conversation, Lead, Message, User
from app.services import conversations as engine
from app.services import media as media_files
from app.services import signals, whatsapp

router = APIRouter(prefix="/api/v1/conversations", tags=["conversations"])


def _conv(db: Session, conv_id: uuid.UUID, user: User) -> tuple[Conversation, Lead]:
    conv = db.get(Conversation, conv_id)
    if conv is None:
        raise ApiError(404, "not_found", "Conversation not found.")
    lead = get_lead(db, conv.lead_id, user)  # enforces agent scope
    return conv, lead


@router.get("")
def list_conversations(
    filter: str = Query("all", pattern="^(all|mine|unread|human|handoff)$"),
    q: str | None = Query(None, max_length=100),
    db: Session = Depends(get_db),
    user: User = Depends(get_current_user),
):
    stmt = scope_leads(
        select(Lead).join(Conversation, Conversation.lead_id == Lead.id)
        .where(Conversation.last_message_at.is_not(None)), user)
    if filter == "mine":
        stmt = stmt.where(Lead.owner_id == user.id)
    elif filter == "unread":
        stmt = stmt.where(Conversation.unread_count > 0)
    elif filter == "human":
        stmt = stmt.where(Conversation.mode == "human")
    elif filter == "handoff":
        stmt = stmt.where(Conversation.state == "handoff", Conversation.mode == "bot")
    if q:
        stmt = stmt.where(Lead.full_name.ilike(f"%{q}%"))
    leads = db.scalars(stmt.order_by(Conversation.last_message_at.desc()).limit(100)).unique().all()
    users = users_by_id(db)
    return {"items": [{**lead_summary(l, users),
                       "last_message_at": l.conversation.last_message_at} for l in leads]}


@router.get("/{conv_id}/messages")
def messages(conv_id: uuid.UUID, mark_read: bool = True, db: Session = Depends(get_db),
             user: User = Depends(get_current_user)):
    conv, lead = _conv(db, conv_id, user)
    rows = db.scalars(select(Message).where(Message.conversation_id == conv.id)
                      .order_by(Message.created_at, Message.id)).all()
    if mark_read and conv.unread_count:
        conv.unread_count = 0
        db.commit()
    users = users_by_id(db)
    return {"conversation": conversation_out(conv, users), "lead": lead_summary(lead, users),
            "messages": [message_out(m, users) for m in rows]}


class VersionBody(BaseModel):
    version: int


@router.post("/{conv_id}/takeover")
def takeover(conv_id: uuid.UUID, body: VersionBody, db: Session = Depends(get_db),
             user: User = Depends(get_current_user)):
    conv, lead = _conv(db, conv_id, user)
    if not is_manager(user) and lead.owner_id not in (None, user.id):
        raise ApiError(403, "forbidden", "Only the lead owner or a manager can take over.")
    engine.takeover(db, conv, user, body.version)
    if lead.owner_id is None:
        lead.owner_id = user.id
    db.commit()
    return conversation_out(conv, users_by_id(db))


@router.post("/{conv_id}/resume-bot")
def resume_bot(conv_id: uuid.UUID, body: VersionBody, db: Session = Depends(get_db),
               user: User = Depends(get_current_user)):
    conv, lead = _conv(db, conv_id, user)
    if conv.mode != "human":
        raise ApiError(409, "not_human", "The bot is already handling this conversation.")
    engine.resume_bot(db, conv, lead, user, body.version)
    db.commit()
    signals.kick_outbox()
    return conversation_out(conv, users_by_id(db))


@router.get("/meta/templates")
def templates(user: User = Depends(get_current_user)):
    """Approved WhatsApp templates an agent can send when the 24-hour window is closed."""
    from app.services import whatsapp

    try:
        return {"items": whatsapp.approved_templates()}
    except whatsapp.WhatsAppError as exc:
        raise ApiError(502, "whatsapp_error", exc.message) from None


class TemplateBody(BaseModel):
    name: str = Field(min_length=1, max_length=200)
    language: str = Field(min_length=2, max_length=20)
    idempotency_key: str | None = Field(None, max_length=100)


@router.post("/{conv_id}/template", status_code=201)
def send_template(conv_id: uuid.UUID, body: TemplateBody, db: Session = Depends(get_db),
                  user: User = Depends(get_current_user)):
    from app.services import whatsapp

    conv, lead = _conv(db, conv_id, user)
    tpl = next((t for t in whatsapp.approved_templates()
                if t["name"] == body.name and t["language"] == body.language), None)
    if tpl is None:
        raise ApiError(404, "template_not_found", "That template is not approved on this WhatsApp account.")
    key = f"agent-tpl:{body.idempotency_key}" if body.idempotency_key else None
    m = engine.agent_send_template(db, conv, lead, user, tpl, key)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ApiError(409, "duplicate", "This message was already sent.") from None
    signals.kick_outbox()
    return message_out(m, users_by_id(db))


class SendBody(BaseModel):
    text: str = Field(min_length=1, max_length=4096)
    idempotency_key: str | None = Field(None, max_length=100)


@router.post("/{conv_id}/messages", status_code=201)
def send(conv_id: uuid.UUID, body: SendBody, db: Session = Depends(get_db),
         user: User = Depends(get_current_user)):
    conv, lead = _conv(db, conv_id, user)
    key = f"agent:{body.idempotency_key}" if body.idempotency_key else None
    m = engine.agent_send(db, conv, lead, user, body.text.strip(), key)
    try:
        db.commit()
    except IntegrityError:
        db.rollback()
        raise ApiError(409, "duplicate", "This message was already sent.") from None
    signals.kick_outbox()
    return message_out(m, users_by_id(db))


@router.post("/{conv_id}/media", status_code=201)
def send_media(conv_id: uuid.UUID, file: UploadFile = File(...), caption: str = Form("", max_length=1024),
               voice: bool = Form(False), db: Session = Depends(get_db), user: User = Depends(get_current_user)):
    """Send a file (PDF, doc, image, video, audio) or a voice note recorded in the browser."""
    conv, lead = _conv(db, conv_id, user)
    engine.check_can_send_media(db, conv, lead)       # fail fast, before storing or uploading anything
    data = file.file.read(media_files.MAX_DOCUMENT + 1)
    if not data:
        raise ApiError(422, "empty_file", "The file is empty.")
    if len(data) > media_files.MAX_DOCUMENT:
        raise ApiError(413, "file_too_large", "This file is larger than WhatsApp's 100 MB limit.")
    name = media_files.safe_name(file.filename or ("voice-note.webm" if voice else "file"))
    mime = media_files.guess_mime(name, file.content_type)
    stored = media_files.store(data, name)
    if voice:
        stored = media_files.to_voice_note(stored)
        name, mime, kind = "voice-note.ogg", "audio/ogg", "voice"
        size = (media_files.media_dir() / stored).stat().st_size
        if size > media_files.RULES["audio"][1]:
            raise ApiError(413, "file_too_large", "Voice notes can be up to 16 MB.")
    else:
        kind, size = media_files.classify(mime, len(data)), len(data)
    try:
        media_id = whatsapp.upload_media(str(media_files.media_dir() / stored), mime, name)
    except whatsapp.WhatsAppError as exc:
        (media_files.media_dir() / stored).unlink(missing_ok=True)
        raise ApiError(502, f"whatsapp_{exc.code}", exc.message) from None
    m = engine.agent_send_media(db, conv, lead, user, kind=kind, media_id=media_id,
                                caption=caption.strip() if kind in ("image", "video", "document") else "",
                                media={"file": stored, "name": name, "mime": mime, "size": size, "wa_id": media_id})
    db.commit()
    signals.kick_outbox()
    return message_out(m, users_by_id(db))


@router.get("/{conv_id}/media/{message_id}")
def get_media(conv_id: uuid.UUID, message_id: uuid.UUID, db: Session = Depends(get_db),
              user: User = Depends(get_current_user)):
    """A file in the chat. Files the customer sent are downloaded from WhatsApp the first time."""
    conv, _ = _conv(db, conv_id, user)
    m = db.get(Message, message_id)
    if m is None or m.conversation_id != conv.id or not (m.payload or {}).get("media"):
        raise ApiError(404, "not_found", "File not found.")
    info = dict(m.payload["media"])
    if not info.get("file"):
        if not info.get("id"):
            raise ApiError(404, "not_found", "File not found.")
        try:
            data, mime = whatsapp.download_media(info["id"])
        except whatsapp.WhatsAppError as exc:
            raise ApiError(502, "whatsapp_error", exc.message) from None
        ext = mimetypes.guess_extension(mime.split(";")[0]) or ""
        info.update(file=media_files.store(data, f"file{ext}"), mime=info.get("mime") or mime, size=len(data))
        m.payload = {**m.payload, "media": info}
        db.commit()
    path = media_files.media_dir() / info["file"]
    if not path.is_file():
        raise ApiError(410, "gone", "This file is no longer stored on the server.")
    return FileResponse(path, media_type=info.get("mime") or "application/octet-stream",
                        filename=info.get("name") or path.name, content_disposition_type="inline")
