"""Reminders for customers who never replied to the welcome message.

Rules (from the client brief):
- Only while the customer has not replied at all (conversation still "template_sent").
- Stop as soon as they reply, opt out, say they are not interested, or an agent takes over.
- Reminders go outside WhatsApp's 24-hour window, so each one is an approved template
  (WHATSAPP_REMINDER_TEMPLATES, sent WHATSAPP_REMINDER_HOURS after the welcome).
- Each reminder is sent at most once; if several are overdue only the latest goes out.
Off unless WHATSAPP_REMINDERS_ENABLED=true.
"""

from datetime import timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import Conversation, Lead, Message
from app.services import whatsapp
from app.services.conversations import enqueue, now, opening_params

DELIVERED = ("accepted", "sent", "delivered", "read")


def _schedule() -> list[tuple[float, str, str]]:
    s = get_settings()
    hours = [float(h) for h in s.whatsapp_reminder_hours.split(",") if h.strip()]
    names = [n.strip() for n in s.whatsapp_reminder_templates.split(",") if n.strip()]
    out = []
    for h, item in zip(hours, names, strict=False):
        name, _, lang = item.partition(":")
        out.append((h, name, lang or "en"))
    return out


def reminders_tick(db: Session) -> int:
    """Queue the reminders that are due now. Returns how many were queued."""
    if not get_settings().whatsapp_reminders_enabled:
        return 0
    schedule = _schedule()
    if not schedule:
        return 0
    try:
        approved = {(t["name"], t["language"]): t for t in whatsapp.approved_templates()}
    except whatsapp.WhatsAppError:
        return 0
    waiting = db.scalars(
        select(Conversation).join(Lead, Lead.id == Conversation.lead_id)
        .where(Conversation.state == "template_sent", Conversation.mode == "bot",
               Lead.consent_status == "opted_in", Lead.status.notin_(("lost", "won")),
               Conversation.created_at >= now() - timedelta(days=30))
    ).all()
    queued = 0
    for conv in waiting:
        opening = db.scalars(select(Message).where(Message.conversation_id == conv.id, Message.direction == "out")
                             .order_by(Message.created_at).limit(1)).first()
        if opening is None or opening.status not in DELIVERED:
            continue  # the welcome itself never went out: nothing to remind about
        hours_since = (now() - (opening.sent_at or opening.created_at)).total_seconds() / 3600
        due = [i for i, (h, _, _) in enumerate(schedule) if hours_since >= h]
        if not due:
            continue
        i = due[-1]
        _, name, lang = schedule[i]
        tpl = approved.get((name, lang))
        if tpl is None:
            continue  # this reminder's template is not approved yet
        lead = db.get(Lead, conv.lead_id)
        params = opening_params(lead)[: tpl["params"]]
        m = enqueue(db, conv, lead, sender_type="template", kind="template",
                    body=whatsapp.render_template_body(tpl["body"], params) or f"Reminder {i + 1}",
                    request=whatsapp.template_payload(lead.phone_e164, name, tpl["language"], params),
                    idempotency_key=f"reminder:{conv.id}:{i + 1}", extra={"reminder": i + 1, "template": name})
        queued += m is not None
    db.commit()
    return queued
