"""Sauvage Homes brief: property-specific flows, typed answers, budget check, team option,
brochure, not-interested, form prefill, reminders and sales alerts."""

import itertools
import time

import pytest
from sqlalchemy import select

from app.core.config import get_settings
from app.models import Conversation, Lead, LeadRequirement, Message, Property
from app.services import importer, notify, whatsapp, workers
from app.services.conversations import parse_inr
from app.services.flows_sauvage import FLOWS, seed_sauvage
from app.services.reminders import reminders_tick
from app.services.webhooks import process_payload
from tests.helpers import HEADER, inbound, row

WA = "919812345678"


@pytest.fixture
def sent(monkeypatch):
    calls: list[dict] = []
    ids = itertools.count(1)
    monkeypatch.setattr(whatsapp, "send", lambda payload: calls.append(payload) or f"wamid.{next(ids)}")
    return calls


def drain():
    while workers.dispatch_one():
        pass


def now_ts() -> str:
    return str(int(time.time()))


def say(db, text=None, reply=None, n=[0]):  # noqa: B006 - message-id counter
    n[0] += 1
    process_payload(db, inbound(f"wamid.in.{n[0]}.{time.time()}", WA, text=text, reply=reply, ts=now_ts()))
    drain()


def start(db, sent, prop="Dia di Reis", **row_kw):
    seed_sauvage(db)
    r = row("700", **row_kw)
    r[5], r[11], r[12], r[13] = prop, "", "", ""   # property; no Looking For / budget / timeline in the form
    importer.import_rows(db, [HEADER, r], source_ref="t", triggered_by="t", force_batch=True)
    drain()
    say(db, text="Start")
    return db.scalar(select(Lead))


def last_question(sent) -> dict:
    """The last question asked (its first message; extra choices follow as "More options")."""
    asks = [p["interactive"] for p in sent if p["type"] == "interactive"]
    return [q for q in asks if not q["body"]["text"].startswith("More options")][-1]


def buttons_after(sent, question: dict) -> list[str]:
    """All button titles of a question, across its "More options" messages."""
    asks = [p["interactive"] for p in sent if p["type"] == "interactive"]
    i = max(k for k, q in enumerate(asks) if q is question)
    titles = []
    for q in asks[i:]:
        if q is not question and not q["body"]["text"].startswith("More options"):
            break
        titles += [b["reply"]["title"] for b in q["action"]["buttons"]]
    return titles


def test_seed_is_idempotent_and_links_each_property_to_its_flow(db):
    assert seed_sauvage(db)["flows_created"] == 3
    assert seed_sauvage(db) == {"flows_created": 0, "flows_updated": 0, "properties_created": 0}
    for p in db.scalars(select(Property)):
        assert p.flow_id is not None


def test_property_name_picks_its_own_flow_and_team_option_is_offered(db, sent):
    lead = start(db, sent, prop="Tres Beleza Villas")
    assert lead.conversation.flow.key == "sauvage_tres_beleza"
    q = last_question(sent)
    assert q["type"] == "list" and q["action"]["button"] == "View all options"   # all answers in one list
    section = q["action"]["sections"][0]
    assert section["title"] == "Buying purpose"
    assert [r["title"] for r in section["rows"]] == ["Holiday home", "Permanent residence", "Investment property",
                                                    "Exploring options", "Speak to our team"]
    assert section["rows"][0]["description"] == "A holiday home in Goa"
    assert "Tres Beleza" in q["body"]["text"]


def test_speak_to_team_hands_over(db, sent):
    lead = start(db, sent)
    say(db, reply=("__team__", "Speak to our team"))
    db.refresh(lead)
    assert lead.conversation.state == "handoff" and lead.conversation.handoff_reason == "asked_for_sales_team"


def test_branching_and_typed_budget_below_price_asks_low_budget_question(db, sent):
    lead = start(db, sent)                       # Dia di Reis starts at 3.85 Cr
    say(db, reply=("purpose_holiday", "Holiday home"))
    assert "How frequently" in last_question(sent)["body"]["text"]      # holiday -> usage question
    say(db, reply=("usage_few", "A few times a year"))
    assert "approximate budget" in last_question(sent)["body"]["text"]
    say(db, text="around 2.5 crore")                                      # typed, below the starting price
    assert "still like to receive" in last_question(sent)["body"]["text"]
    req = db.scalar(select(LeadRequirement).where(LeadRequirement.lead_id == lead.id,
                                                   LeadRequirement.field_key == "budget"))
    assert req.display == "around 2.5 crore" and req.value == "typed_25000000"


def test_typed_budget_above_price_continues_to_timeline(db, sent):
    start(db, sent)
    say(db, reply=("purpose_permanent", "Permanent residence"))         # Dia: permanent -> budget
    say(db, text="5 cr")
    assert "planning to make a purchase" in last_question(sent)["body"]["text"]


def test_brochure_is_sent_as_a_document(db, sent):
    lead = start(db, sent)
    lead.prop.brochure_url = "https://example.com/dia-di-reis.pdf"
    db.commit()
    say(db, reply=("purpose_permanent", "Permanent residence"))
    say(db, reply=("budget_more_info", "Tell me more first"))
    docs = [p for p in sent if p["type"] == "document"]
    assert docs and docs[0]["document"]["link"] == "https://example.com/dia-di-reis.pdf"
    assert docs[0]["document"]["filename"] == "Dia-di-Reis-brochure.pdf"


def test_full_path_to_site_visit_scores_hot_and_saves_answers(db, sent):
    lead = start(db, sent)
    for rid in ("purpose_permanent", "budget_4_to_5_cr", "tl_immediate", "int_beach", "ns_visit"):
        say(db, reply=(rid, rid))
    say(db, text="14 Dec")                                                # typed visit date
    say(db, reply=("vt_evening", "Evening"))
    db.refresh(lead)
    answers = {r.field_key: r.display for r in lead.requirements}
    assert answers["visit_day"] == "14 Dec" and answers["visit_time"] == "Evening"
    assert lead.priority == "hot" and lead.conversation.state == "completed"


def test_not_interested_stops_and_marks_lost(db, sent):
    lead = start(db, sent)
    say(db, text="Sorry, I'm not interested")
    db.refresh(lead)
    assert lead.status == "lost" and lead.conversation.state == "closed"
    n = len(sent)
    say(db, reply=("purpose_holiday", "Holiday home"))
    assert len(sent) == n                                                 # automation stopped


def test_form_answer_skips_the_question(db, sent):
    seed_sauvage(db)
    r = row("701")
    r[5], r[11], r[12], r[13] = "Dia di Reis", "", "", "within 3 months"
    importer.import_rows(db, [HEADER, r], source_ref="t", triggered_by="t", force_batch=True)
    drain()
    say(db, text="Start")
    say(db, reply=("purpose_permanent", "Permanent residence"))
    say(db, reply=("budget_4_to_5_cr", "₹4–5 Cr"))
    assert "interests you most" in last_question(sent)["body"]["text"]     # timeline skipped
    lead = db.scalar(select(Lead))
    tl = next(r for r in lead.requirements if r.field_key == "timeline")
    assert tl.value == "3_months" and tl.source == "form"


def test_flow_editor_round_trip_keeps_new_settings(db, client, make_user, login):
    seed_sauvage(db)
    h = login(make_user("admin"))
    fl = next(f for f in client.get("/api/v1/flows", headers=h).json()["items"] if f["key"] == "sauvage_casa_amigos")
    body = {k: fl[k] for k in ("name", "intro_message", "closing_message", "questions", "rules")}
    r = client.put(f"/api/v1/flows/{fl['id']}", json=body, headers=h)
    assert r.status_code == 200, r.text
    budget = next(q for q in r.json()["questions"] if q["key"] == "budget")
    assert budget["budget_check"] and budget["low_budget_next"] == "low_budget" and budget["team_option"]
    assert any(o.get("send_brochure") for o in budget["options"])


def test_property_update_from_old_screen_keeps_its_flow(db, client, make_user, login):
    seed_sauvage(db)
    h = login(make_user("admin"))
    p = db.scalar(select(Property).where(Property.name == "Casa Amigos"))
    flow_id = p.flow_id
    old_screen = {"name": "Casa Amigos", "property_type": "villa", "location": "Colvale, North Goa",
                  "price_min": 195_000_000, "price_max": None, "possession": "Dec 2028", "description": "x",
                  "brochure_url": None, "is_active": True}
    assert client.put(f"/api/v1/properties/{p.id}", json=old_screen, headers=h).status_code == 200
    db.refresh(p)
    assert p.flow_id == flow_id and p.possession == "Dec 2028"


def test_reminders_only_for_silent_customers_and_once(db, sent, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "whatsapp_reminders_enabled", True)
    monkeypatch.setattr(s, "whatsapp_reminder_hours", "0,1000")
    monkeypatch.setattr(whatsapp, "approved_templates", lambda *a, **k: [
        {"name": "lead_reminder_1", "language": "en", "category": "MARKETING", "params": 2, "buttons": [],
         "body": "Hi {{1}}, just checking if you got a chance to go through the details of {{2}}."}])
    seed_sauvage(db)
    r = row("702")
    r[5] = "Casa Amigos"
    importer.import_rows(db, [HEADER, r], source_ref="t", triggered_by="t", force_batch=True)
    drain()
    assert reminders_tick(db) == 1
    drain()
    assert reminders_tick(db) == 0                                        # never twice
    rem = [p for p in sent if p["type"] == "template" and p["template"]["name"] == "lead_reminder_1"]
    assert len(rem) == 1 and rem[0]["template"]["components"][0]["parameters"][1]["text"] == "Casa Amigos"
    say(db, text="Start")
    conv = db.scalar(select(Conversation))
    assert conv.state == "asking" and reminders_tick(db) == 0             # replied: reminders stop


def test_reminders_off_by_default(db, sent):
    seed_sauvage(db)
    r = row("703")
    r[5] = "Casa Amigos"
    importer.import_rows(db, [HEADER, r], source_ref="t", triggered_by="t", force_batch=True)
    drain()
    assert reminders_tick(db) == 0


def test_sales_alert_email_on_handoff(db, sent, monkeypatch):
    s = get_settings()
    monkeypatch.setattr(s, "smtp_host", "smtp.example.com")
    monkeypatch.setattr(s, "smtp_from", "crm@example.com")
    monkeypatch.setattr(s, "sales_alert_emails", "sales@example.com")
    mails: list = []
    monkeypatch.setattr(notify, "_send", lambda to, subject, body: mails.append((to, subject, body)))

    class Now:  # run the background thread inline
        def __init__(self, target, args, daemon):
            self.t, self.a = target, args

        def start(self):
            self.t(*self.a)
    monkeypatch.setattr(notify.threading, "Thread", Now)
    start(db, sent)
    say(db, reply=("__team__", "Speak to our team"))
    assert mails and mails[0][0] == ["sales@example.com"] and "Test Buyer" in mails[0][1]
    assert "+919812345678" in mails[0][2]


def test_sales_alerts_off_without_smtp(db, sent, monkeypatch):
    called = []
    monkeypatch.setattr(notify, "_send", lambda *a: called.append(a))
    start(db, sent)
    say(db, reply=("__team__", "Speak to our team"))
    assert called == []


@pytest.mark.parametrize("text,amount", [("2.5 cr", 25_000_000), ("80 lakh", 8_000_000), ("3-4 crore", 40_000_000),
                                         ("Rs 1,20,00,000", 12_000_000), ("between 50 and 60 lakhs", 6_000_000),
                                         ("not sure", None), ("4", None)])
def test_parse_inr(text, amount):
    assert parse_inr(text) == amount


def test_reminder_button_asking_for_a_call_alerts_sales(db, sent):
    seed_sauvage(db)
    r = row("704")
    r[5] = "Dia di Reis"
    importer.import_rows(db, [HEADER, r], source_ref="t", triggered_by="t", force_batch=True)
    drain()
    say(db, text="Arrange a call")                       # quick-reply button on a reminder template
    lead = db.scalar(select(Lead))
    assert lead.conversation.state == "handoff"


def test_templates_follow_meta_rules():
    import re

    from app.services.flows_sauvage import TEMPLATES

    for t in TEMPLATES:
        body = next(c for c in t["components"] if c["type"] == "BODY")
        n = len(set(re.findall(r"\{\{(\d+)\}\}", body["text"])))
        assert len(body["example"]["body_text"][0]) == n and not body["text"].startswith("{{")
        for c in t["components"]:
            for b in c.get("buttons", []):
                assert len(b["text"]) <= 25


def test_brief_flows_respect_whatsapp_limits():
    for spec in FLOWS.values():
        for q in spec["questions"]:
            assert len(q["options"]) + (1 if q.get("team_option") else 0) <= 10
            for o in q["options"]:
                assert len(o["title"]) <= 20 and len(o.get("description", "")) <= 72   # fits a button


def test_short_questions_use_buttons_and_groups_are_optional(db, sent):
    lead = start(db, sent)
    say(db, reply=("purpose_permanent", "Permanent residence"))
    say(db, text="2 crore")                                             # below the price -> 3 answers + team
    q = last_question(sent)
    assert "still like to receive" in q["body"]["text"] and q["type"] == "list"   # 4 choices -> list
    flow = lead.conversation.flow
    qs = [dict(x) for x in flow.questions]
    for x in qs:
        x["as_buttons"] = True
    flow.questions = qs
    db.commit()
    say(db, reply=("low_call", "Yes, arrange a call"))
    q = last_question(sent)
    assert q["type"] == "button" and buttons_after(sent, q)[-1] == "Speak to our team"   # groups of 3 buttons


def test_messages_sent_together_keep_their_order(db, sent):
    lead = start(db, sent)
    say(db, reply=("purpose_permanent", "Permanent residence"))
    n = len(sent)
    say(db, reply=("budget_more_info", "Tell me more first"))           # details card, then the next question
    after = sent[n:]
    assert after[0]["type"] == "text" and "Dia di Reis" in after[0]["text"]["body"]
    assert "planning to make a purchase" in after[1]["interactive"]["body"]["text"]
    msgs = db.scalars(select(Message).where(Message.direction == "out").order_by(Message.created_at)).all()
    assert len({m.created_at for m in msgs}) == len(msgs)               # every message has its own time
