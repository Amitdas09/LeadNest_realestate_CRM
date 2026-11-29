"""Deterministic WhatsApp conversation engine.

The engine — not the customer's text and not any model — decides the next
question. Every outbound message goes through the outbox (Message rows with
status "queued"); the dispatcher re-checks consent, opt-out, service window
and takeover at send time, so a message queued before a takeover or a STOP is
never delivered.
"""

import re
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.core.errors import ApiError
from app.models import (
    ConsentRecord,
    Conversation,
    FollowUp,
    Lead,
    LeadRequirement,
    Message,
    QuestionFlow,
    Suppression,
    User,
)
from app.services import audit, whatsapp
from app.services.notify import notify_sales
from app.services.phones import phone_hash

WINDOW = timedelta(hours=24)
STOP_WORDS = {"stop", "unsubscribe", "optout", "opt out", "stopmessages", "stop messages", "cancel"}
HUMAN_PATTERNS = re.compile(
    r"\b(agent|human|real person|talk to (someone|a person|you)|speak to|call me|executive|customer care|"
    r"arrange a call|schedule a call|book a (site )?visit)\b", re.I
)
# Shown as the last choice on questions with "team_option": true; picking it hands the chat to sales.
TEAM_OPTION = {"id": "__team__", "title": "Speak to our team", "value": "speak_to_team",
               "description": "Talk to our sales team directly"}
NOT_INTERESTED = re.compile(
    r"\b(not interested|no longer interested|not looking( anymore)?|don'?t (contact|message|call) me|"
    r"do not (contact|message|call) me|no thanks?,? not interested)\b", re.I)
MAX_ATTEMPTS = 2
OPEN_STATUSES = ("new", "contacted", "follow_up", "qualified", "site_visit", "negotiation", "nurture")


def now() -> datetime:
    return datetime.now(UTC)


def window_open(conv: Conversation) -> bool:
    return conv.window_expires_at is not None and conv.window_expires_at > now()


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _first_name(lead: Lead) -> str:
    return (lead.full_name or "").split(" ")[0] or "there"


def _inr(v: int) -> str:
    return f"₹{v / 10_000_000:.2f}".rstrip("0").rstrip(".") + " Cr" if v >= 10_000_000 else f"₹{v / 100_000:.0f} Lakh"


def sheet_value(lead: Lead, canon: str) -> str:
    """A value from the lead's own form row (e.g. canon="form_name" -> the Property column)."""
    from app.services.importer import FIELD_ALIASES, norm_header  # local import: importer imports us

    by_norm = {norm_header(k): str(v).strip() for k, v in (lead.raw or {}).items() if not str(k).startswith("__")}
    return next((by_norm[a] for a in FIELD_ALIASES.get(canon, []) if by_norm.get(a)), "")


def property_name(lead: Lead) -> str:
    """The property the customer enquired about, as their lead form says it."""
    return sheet_value(lead, "form_name") or (lead.prop.name if lead.prop else "") or get_settings().business_name


def enquiry_card(lead: Lead) -> str:
    """What the customer asked for in the lead form, one line per answer."""
    rows = (("🏠", lead.interest or sheet_value(lead, "interest")), ("💰", lead.budget_text or sheet_value(lead, "budget")),
            ("📍", sheet_value(lead, "preferred_location")), ("📝", sheet_value(lead, "details")))
    return "\n".join(f"{icon} {value}" for icon, value in rows if value)


def property_details(lead: Lead) -> str:
    """Card for the property: the verified CRM record when the form names a known property,
    otherwise exactly what the customer wrote in the lead form (never invented)."""
    p = lead.prop
    if p is None:
        return enquiry_card(lead)
    lines = []
    if p.location:
        lines.append(f"📍 {p.location}")
    if p.price_min and p.price_max:
        lines.append(f"💰 {_inr(p.price_min)} – {_inr(p.price_max)}")
    elif p.price_min:
        lines.append(f"💰 From {_inr(p.price_min)}")
    if p.possession:
        lines.append(f"🏗️ {p.possession}")
    if p.availability:
        lines.append(f"✅ {p.availability}")
    return "\n".join(lines)


def _fmt(template: str, lead: Lead) -> str:
    return (
        template.replace("{name}", _first_name(lead))
        .replace("{property}", property_name(lead))
        .replace("{property_details}", property_details(lead))
        .replace("{brochure}", f"\n📄 Brochure: {lead.prop.brochure_url}" if lead.prop and lead.prop.brochure_url else "")
        .replace("{business}", get_settings().business_name)
    )


def touch(conv: Conversation, lead: Lead, preview: str) -> None:
    conv.last_message_at = now()
    conv.last_message_preview = preview.replace("\n", " ")[:200]
    lead.last_activity_at = now()


def ensure_conversation(db: Session, lead: Lead) -> Conversation:
    if lead.conversation is None:
        flow_id = lead.form.flow_id if lead.form else None
        conv = Conversation(lead_id=lead.id, flow_id=flow_id)
        db.add(conv)
        db.flush()
        db.refresh(lead)
    return lead.conversation  # type: ignore[return-value]


def is_suppressed(db: Session, e164: str) -> bool:
    return db.scalar(select(Suppression.id).where(Suppression.phone_hash == phone_hash(e164))) is not None


# ---------------------------------------------------------------- outbox


def enqueue(
    db: Session,
    conv: Conversation,
    lead: Lead,
    *,
    sender_type: str,
    kind: str,
    body: str,
    request: dict[str, Any],
    idempotency_key: str | None = None,
    user: User | None = None,
    extra: dict[str, Any] | None = None,
) -> Message | None:
    if idempotency_key and db.scalar(select(Message.id).where(Message.idempotency_key == idempotency_key)):
        return None  # already queued/sent once: never send twice
    m = Message(
        conversation_id=conv.id,
        direction="out",
        sender_type=sender_type,
        sender_user_id=user.id if user else None,
        kind=kind,
        body=body,
        payload={"request": request, **(extra or {})},
        idempotency_key=idempotency_key,
        status="queued",
        created_at=_next_stamp(),
    )
    db.add(m)
    touch(conv, lead, body)
    return m


_last_stamp: list[datetime] = [datetime.min.replace(tzinfo=UTC)]


def _next_stamp() -> datetime:
    """A strictly increasing timestamp, so messages queued together go out (and show) in order.

    The database default is the transaction's start time, which is the same for every message
    queued in one go (e.g. a reply followed by the next question).
    """
    t = max(now(), _last_stamp[0] + timedelta(microseconds=1))
    _last_stamp[0] = t
    return t


def send_bot_text(db: Session, conv: Conversation, lead: Lead, text: str, extra: dict | None = None) -> None:
    enqueue(db, conv, lead, sender_type="bot", kind="text", body=text,
            request=whatsapp.text_payload(lead.phone_e164, text), extra=extra)


# ---------------------------------------------------------------- start


# Lead-form details a sheet lead must have before the automatic first message goes out.
SHEET_REQUIRED_DETAILS: tuple[tuple[str, str], ...] = (("full_name", "name"), ("email", "email"), ("city", "city"))


def form_summary(lead: Lead) -> str:
    """'3 BHK · 80 lakh - 1 crore · Patia' from the lead form, for the first message."""
    from app.services.importer import form_answers  # local import: the importer imports this module

    keep = ("Looking for", "Budget", "Preferred location")
    return " · ".join(a["value"] for a in form_answers(lead.raw or {}) if a["label"] in keep)


def opening_text(lead: Lead) -> str:
    """First message when the 24-hour window is already open (no template needed)."""
    text = f"Hi {_first_name(lead)} 👋 Thanks for your enquiry about *{property_name(lead)}*."
    mine = enquiry_card(lead)
    if mine:
        text += f"\n\n*Your enquiry*\n{mine}"
    if lead.prop is not None:  # the form names a property we have verified details for
        card = property_details(lead)
        if card:
            text += f"\n\n*About {lead.prop.name}*\n{card}"
    return text + "\n\n"


def phone_window(db: Session, lead: Lead) -> datetime | None:
    """WhatsApp's 24-hour window belongs to the phone number, whichever enquiry it came from."""
    return db.scalar(select(func.max(Conversation.window_expires_at))
                     .join(Lead, Lead.id == Conversation.lead_id).where(Lead.phone_e164 == lead.phone_e164))


def supersede_older(db: Session, lead: Lead) -> int:
    """A newer enquiry from the same number wins: close the older enquiries' bot chats."""
    older = db.scalars(
        select(Conversation).join(Lead, Lead.id == Conversation.lead_id)
        .where(Lead.phone_e164 == lead.phone_e164, Lead.id != lead.id, Conversation.mode == "bot",
               Conversation.state.in_(("new", "template_sent", "asking")))
    ).all()
    for c in older:
        c.state = "closed"
        audit.record(db, action="conversation.superseded", entity_type="lead", entity_id=c.lead_id, system=True,
                     details={"newer_lead": str(lead.id)})
    return len(older)


def missing_details(lead: Lead) -> list[str]:
    """Lead-form fields still empty on a sheet lead (consent is checked separately)."""
    if lead.source != "sheet":
        return []
    return [label for attr, label in SHEET_REQUIRED_DETAILS if not (getattr(lead, attr) or "").strip()]


def start_conversation(db: Session, lead: Lead, actor: User | None = None) -> tuple[bool, str]:
    """Queue the approved opening template. Returns (queued, reason).

    Automatic starts (actor is None) wait until the lead form is complete; an agent
    can still start a conversation by hand.
    """
    conv = ensure_conversation(db, lead)
    if lead.consent_status != "opted_in":
        return False, "no_consent"
    if actor is None and missing_details(lead):
        return False, "incomplete"
    if is_suppressed(db, lead.phone_e164):
        return False, "opted_out"
    if conv.state not in ("new",):
        return False, "already_started"
    if conv.flow_id is None:
        # Neither "Looking For" nor the form mapping tells us which questions to ask.
        return False, "no_question_flow"
    window = phone_window(db, lead)
    if window is not None and window > now():
        # The customer wrote to us in the last 24 h (e.g. a new enquiry from the same number):
        # skip the template and open with the enquiry details and the first question.
        conv.window_expires_at = window
        conv.state, conv.question_index, conv.attempts = "asking", 0, 0
        ask_current(db, conv, lead, prefix=opening_text(lead), extra={"opening": True},
                    idempotency_key=f"opening:{lead.id}")
        audit.record(db, action="conversation.started", entity_type="lead", entity_id=lead.id,
                     actor=actor, system=actor is None, details={"direct": True})
        return True, "queued"
    tpl = opening_template()
    if tpl is None:
        # Only the generic template is approved and it is switched off: wait for approval.
        return False, "awaiting_template"
    name, lang, tpl_body, n_params = tpl
    params = opening_params(lead)[:n_params]
    body = whatsapp.render_template_body(tpl_body, params) if tpl_body else f"Opening template · {name}"
    m = enqueue(
        db, conv, lead,
        sender_type="template", kind="template",
        body=body,
        request=whatsapp.template_payload(lead.phone_e164, name, lang, params),
        idempotency_key=f"opening:{lead.id}",
        user=actor,
        extra={"opening": True, "template": name},
    )
    if m is None:
        return False, "already_started"
    conv.state = "template_sent"
    audit.record(db, action="conversation.started", entity_type="lead", entity_id=lead.id,
                 actor=actor, system=actor is None, details={"template": name})
    return True, "queued"


def opening_template() -> tuple[str, str, str, int] | None:
    """(name, language, body, number of variables) of the best APPROVED opening template.

    Preference order comes from WHATSAPP_OPENING_TEMPLATES; if none is approved yet the
    fallback (hello_world) is used, so LeadNest switches by itself once Meta approves one.
    Returns None when the fallback is switched off (WHATSAPP_ALLOW_GENERIC_OPENING=false).
    """
    s = get_settings()
    try:
        approved = {(t["name"], t["language"]): t for t in whatsapp.approved_templates()}
    except whatsapp.WhatsAppError:
        approved = {}
    for item in (x.strip() for x in s.whatsapp_opening_templates.split(",")):
        name, _, lang = item.partition(":")
        t = approved.get((name, lang or "en"))
        if t is not None:
            return t["name"], t["language"], t["body"], t["params"]
    if not s.whatsapp_allow_generic_opening:
        return None
    fb = approved.get((s.whatsapp_opening_template, s.whatsapp_opening_template_lang))
    return (s.whatsapp_opening_template, s.whatsapp_opening_template_lang,
            fb["body"] if fb else "", fb["params"] if fb else 0)


def opening_params(lead: Lead) -> list[str]:
    """Template variables in order: name, property, looking for, budget, preferred location.

    WhatsApp rejects empty or multi-line variables, so blanks become "Not specified".
    """
    def clean(v: str) -> str:
        return re.sub(r"\s+", " ", v or "").strip()[:200] or "Not specified"
    return [clean(_first_name(lead)), clean(property_name(lead)), clean(lead.interest or sheet_value(lead, "interest")),
            clean(lead.budget_text or sheet_value(lead, "budget")), clean(sheet_value(lead, "preferred_location"))]


# ---------------------------------------------------------------- questions


def _questions(conv: Conversation) -> list[dict[str, Any]]:
    return list(conv.flow.questions) if conv.flow else []


def send_options(q: dict[str, Any]) -> list[dict[str, Any]]:
    """The choices shown for a question (plus "Speak to our team" when the question asks for it)."""
    return list(q.get("options") or []) + ([TEAM_OPTION] if q.get("team_option") else [])


def _form_answer(lead: Lead, q: dict[str, Any]) -> dict[str, Any] | None:
    """The option the lead form already answered for this question (question "form_field"), if any."""
    field_name = q.get("form_field")
    if not field_name or not q.get("options"):
        return None
    own = {"interest": lead.interest, "budget": lead.budget_text, "timeline": lead.timeline_text}.get(field_name)
    value = own or sheet_value(lead, field_name)
    return match_option(q, None, value) if value else None


def skip_answered(db: Session, conv: Conversation, lead: Lead, qs: list[dict[str, Any]]) -> bool:
    """Skip questions the lead form already answered (saved as source "form").

    Returns False when that finished the flow (nothing left to ask).
    """
    while conv.question_index < len(qs):
        q = qs[conv.question_index]
        option = _form_answer(lead, q)
        if option is None:
            return True
        save_requirement(db, lead, q, option, "(answered in the lead form)", source="form")
        nxt = next_index(qs, conv.question_index, option)
        if nxt in (END, HANDOFF) or nxt >= len(qs):
            conv.question_index = len(qs)
            complete(db, conv, lead)
            return False
        conv.question_index = nxt
    return True


def ask_current(db: Session, conv: Conversation, lead: Lead, prefix: str = "",
                extra: dict[str, Any] | None = None, idempotency_key: str | None = None) -> None:
    qs = _questions(conv)
    if not skip_answered(db, conv, lead, qs) or conv.question_index >= len(qs):
        return
    q = qs[conv.question_index]
    body = f"{prefix}{q['prompt']}"
    options = send_options(q)
    # More than 3 choices: one list ("View all options") by default; button groups only when asked.
    groups = whatsapp.button_groups(options) if q.get("as_buttons") else None
    if groups:
        # More than 3 choices: tap buttons in groups of 3 (question first, then "More options").
        for n, chunk in enumerate(groups):
            text = body if n == 0 else "More options 👇"
            enqueue(db, conv, lead, sender_type="bot", kind="buttons", body=text,
                    request=whatsapp.question_payload(lead.phone_e164, text, chunk),
                    idempotency_key=idempotency_key if n == 0 else None,
                    extra={"question_key": q["key"], "options": [o["title"] for o in chunk],
                           **((extra or {}) if n == 0 else {})})
        return
    request = whatsapp.question_payload(lead.phone_e164, body, options, section_title=q.get("label", ""))
    kind = "text" if request["type"] == "text" else ("buttons" if request["interactive"]["type"] == "button" else "list")
    enqueue(
        db, conv, lead,
        sender_type="bot",
        kind=kind,
        body=body,
        request=request,
        idempotency_key=idempotency_key,
        extra={"question_key": q["key"], "options": [o["title"] for o in options], **(extra or {})},
    )


_AMOUNT = re.compile(r"(\d+(?:\.\d+)?)\s*(cr|crore|crores|l|lac|lacs|lakh|lakhs|k|thousand)?\b", re.I)


def parse_inr(text: str) -> int | None:
    """Rupee amount from a typed budget: "2.5 cr" -> 25000000, "80 lakh" -> 8000000. None if unclear.

    Ranges ("3-4 crore") use the upper figure, so a customer is never wrongly marked as below budget.
    """
    found = []
    unit_seen = None
    for num, unit in reversed(_AMOUNT.findall(text.replace(",", ""))):
        unit = (unit or unit_seen or "").lower()
        unit_seen = unit or unit_seen
        mult = 10_000_000 if unit.startswith("cr") else 100_000 if unit in ("l", "lac", "lacs", "lakh", "lakhs") \
            else 1_000 if unit in ("k", "thousand") else (1 if float(num) >= 100_000 else None)
        if mult:
            found.append(int(float(num) * mult))
    return max(found) if found else None


def not_interested(db: Session, conv: Conversation, lead: Lead) -> None:
    """The customer clearly said they are not interested: stop the automation, mark the lead lost."""
    old = lead.status
    lead.status, lead.status_reason = "lost", "Customer said they are not interested (WhatsApp)"
    conv.state = "closed"
    db.execute(update(Message).where(Message.conversation_id == conv.id, Message.status == "queued")
               .values(status="blocked", error_code="not_interested", error_message="Customer is not interested"))
    send_bot_text(db, conv, lead, "Thank you for letting us know. We won't message you about this again. "
                                  "If you change your mind, just reply here anytime. 🙏")
    audit.record(db, action="lead.status_change", entity_type="lead", entity_id=lead.id, system=True,
                 details={"from": old, "to": "lost", "reason": "not_interested"})


def match_option(q: dict[str, Any], reply_id: str | None, text: str) -> dict[str, Any] | None:
    options = q["options"]
    if reply_id:
        for o in options:
            if o["id"] == reply_id:
                return o
    t = _norm(text)
    if not t:
        return None
    if t.isdigit() and 1 <= int(t) <= len(options):
        return options[int(t) - 1]
    for o in options:
        if t in (_norm(o["title"]), _norm(str(o["value"]))):
            return o
    contained = [o for o in options if _norm(o["title"]) and _norm(o["title"]) in t]
    return contained[0] if len(contained) == 1 else None


def save_requirement(db: Session, lead: Lead, q: dict, option: dict, original: str,
                     source: str = "whatsapp", user: User | None = None) -> None:
    stmt = pg_insert(LeadRequirement).values(
        lead_id=lead.id, field_key=q["key"], label=q.get("label", q["key"]), value=str(option["value"]),
        display=option["title"], source=source, original_text=original[:500],
        updated_by=user.id if user else None,
    )
    stmt = stmt.on_conflict_do_update(
        constraint="uq_lead_requirements_lead_field",
        set_={"value": stmt.excluded.value, "display": stmt.excluded.display, "source": stmt.excluded.source,
              "original_text": stmt.excluded.original_text, "updated_by": stmt.excluded.updated_by,
              "updated_at": func.now()},
    )
    db.execute(stmt)
    db.expire(lead, ["requirements"])


def _answers(lead: Lead) -> dict[str, str]:
    return {r.field_key: r.value for r in lead.requirements}


def compute_priority(flow: QuestionFlow, answers: dict[str, str], price_min: int | None) -> str:
    rules = flow.rules or {}
    hot, warm = rules.get("hot", {}), rules.get("warm", {})
    t, n, b = answers.get("timeline"), answers.get("next_step"), answers.get("budget")
    # HOT: timeline AND next step match (AND budget, when the flow lists matching budgets).
    # WARM: timeline matches, OR (when listed) the next step or the budget matches.
    if t in hot.get("timeline_in", []) and n in hot.get("next_step_in", []) \
            and ("budget_in" not in hot or b in hot["budget_in"]):
        p = "hot"
    elif t in warm.get("timeline_in", []) or n in warm.get("next_step_in", []) or b in warm.get("budget_in", []):
        p = "warm"
    else:
        p = "cold"
    if rules.get("budget_below_min_downgrade") and price_min:
        budget_q = next((q for q in flow.questions if q["key"] == "budget"), None)
        if budget_q and answers.get("budget"):
            opt = next((o for o in budget_q["options"] if str(o["value"]) == answers["budget"]), None)
            if opt and opt.get("max") and opt["max"] < price_min:
                p = {"hot": "warm", "warm": "cold", "cold": "cold"}[p]
    return p


def assign_owner_if_none(db: Session, lead: Lead) -> None:
    if lead.owner_id is not None:
        return
    open_count = (
        select(func.count(Lead.id))
        .where(Lead.owner_id == User.id, Lead.status.in_(OPEN_STATUSES))
        .correlate(User)
        .scalar_subquery()
    )
    agent = db.scalars(
        select(User).where(User.role == "agent", User.is_active.is_(True)).order_by(open_count, User.created_at)
    ).first()
    if agent:
        lead.owner_id = agent.id
        audit.record(db, action="lead.owner_change", entity_type="lead", entity_id=lead.id, system=True,
                     details={"to": str(agent.id), "via": "auto_assign"})


def _follow_up(db: Session, lead: Lead, due_in: timedelta, note: str) -> None:
    db.add(FollowUp(lead_id=lead.id, assigned_to=lead.owner_id, due_at=now() + due_in, note=note))


def complete(db: Session, conv: Conversation, lead: Lead, closing: bool = True, notify: bool = True) -> None:
    conv.state = "completed"
    db.flush()
    answers = _answers(lead)
    priority = compute_priority(conv.flow, answers, lead.prop.price_min if lead.prop else None)  # type: ignore[arg-type]
    lead.priority = priority
    if lead.status in ("new", "contacted", "nurture"):
        old = lead.status
        lead.status = "qualified"
        audit.record(db, action="lead.status_change", entity_type="lead", entity_id=lead.id, system=True,
                     details={"from": old, "to": "qualified"})
    assign_owner_if_none(db, lead)
    due = {"hot": timedelta(minutes=15), "warm": timedelta(days=1), "cold": timedelta(days=3)}[priority]
    step = {"site_visit": "Book site visit", "call": "Call customer", "details": "Send project details",
            "brochure": "Follow up after the brochure"}.get(answers.get("next_step", ""), "Contact customer")
    extra = [r.display for r in lead.requirements if r.field_key in ("visit_day", "visit_time", "call_time")]
    _follow_up(db, lead, due, f"{step}{' · ' + ', '.join(extra) if extra else ''} "
                              f"({priority.upper()} lead, qualified on WhatsApp)")
    if notify and (priority == "hot" or answers.get("next_step") in ("site_visit", "call")):
        notify_sales(db, lead, f"{priority.upper()} lead · {step}{' · ' + ', '.join(extra) if extra else ''}")
    if closing and conv.flow and conv.flow.closing_message:
        send_bot_text(db, conv, lead, _fmt(conv.flow.closing_message, lead))
    audit.record(db, action="lead.qualified", entity_type="lead", entity_id=lead.id, system=True,
                 details={"priority": priority, "answers": answers})


def handoff(db: Session, conv: Conversation, lead: Lead, reason: str, ack: str | None = None) -> None:
    conv.state = "handoff"
    conv.handoff_reason = reason
    if ack:
        send_bot_text(db, conv, lead, ack)
    assign_owner_if_none(db, lead)
    _follow_up(db, lead, timedelta(minutes=15), f"Customer needs a person: {reason.replace('_', ' ')}")
    audit.record(db, action="conversation.handoff", entity_type="lead", entity_id=lead.id, system=True,
                 details={"reason": reason})
    notify_sales(db, lead, f"Customer wants to talk to the team ({reason.replace('_', ' ')})")


STOP_CONFIRMATION = ("Okay, we've stopped this chat. You won't get more messages about this enquiry. "
                     "If you enquire again later, we'll be happy to help.")


def opt_out(db: Session, conv: Conversation, lead: Lead, via: str, actor: User | None = None) -> None:
    """The customer asked to stop: end THIS enquiry's chat.

    Only this enquiry is stopped. The number itself is not blocked, so a new lead-form
    submission (which carries fresh WhatsApp consent) starts a new chat.
    """
    lead.consent_status = "opted_out"
    db.add(ConsentRecord(lead_id=lead.id, status="opted_out", source=via,
                         evidence=f"Customer asked to stop this chat via {via}", changed_by=actor.id if actor else None))
    conv.state = "opted_out"
    # Anything still waiting to go out for this chat is cancelled.
    db.execute(update(Message).where(Message.conversation_id == conv.id, Message.status == "queued")
               .values(status="blocked", error_code="opted_out", error_message="Customer stopped this chat"))
    send_bot_text(db, conv, lead, STOP_CONFIRMATION, extra={"opt_out_confirmation": True})
    audit.record(db, action="consent.opt_out", entity_type="lead", entity_id=lead.id,
                 actor=actor, system=actor is None, details={"via": via})


# ---------------------------------------------------------------- inbound


def handle_inbound(db: Session, conv: Conversation, lead: Lead, text: str, reply_id: str | None) -> None:
    """Decide what the bot does with one customer message."""
    if _norm(text) in {_norm(w) for w in STOP_WORDS} or (reply_id or "").lower() == "stop":
        if conv.state != "opted_out":
            opt_out(db, conv, lead, via="whatsapp")
        return

    # Human mode or waiting for an agent: the bot never answers.
    if conv.mode == "human" or conv.state in ("handoff", "opted_out", "closed", "completed"):
        return
    if conv.flow is None:
        handoff(db, conv, lead, "no_question_flow")
        return

    qs = _questions(conv)
    if conv.state in ("new", "template_sent"):
        if _norm(text) in ("notnow", "later", "no") or reply_id == "not_now":
            lead.status = "nurture"
            conv.state = "closed"
            send_bot_text(db, conv, lead, "No problem! We'll be here whenever you're ready. 🙂")
            return
        if NOT_INTERESTED.search(text):
            not_interested(db, conv, lead)
            return
        if HUMAN_PATTERNS.search(text) or _norm(text) == _norm(TEAM_OPTION["title"]):
            # e.g. the welcome template's "Speak to our team" button
            handoff(db, conv, lead, "asked_for_sales_team",
                    ack="Sure! Our sales team will get in touch with you shortly. 🙏")
            return
        conv.state = "asking"
        conv.question_index = 0
        conv.attempts = 0
        intro = _fmt(conv.flow.intro_message, lead).rstrip() + "\n\n" if conv.flow.intro_message else ""
        summary = form_summary(lead)
        if summary and lead.prop is not None:  # without a CRM card the intro already shows the form answers
            intro += f"You mentioned: {summary}\n\n"
        ask_current(db, conv, lead, prefix=intro)
        return

    if conv.state != "asking" or conv.question_index >= len(qs):
        return

    q = qs[conv.question_index]
    option = match_option(q, reply_id, text)
    if option is None and q.get("team_option") and (
            reply_id == TEAM_OPTION["id"] or _norm(text) == _norm(TEAM_OPTION["title"])):
        handoff(db, conv, lead, "asked_for_sales_team",
                ack="Sure! Our sales team will get in touch with you shortly. 🙏")
        return
    if option is None and NOT_INTERESTED.search(text):
        not_interested(db, conv, lead)
        return
    if option is None and HUMAN_PATTERNS.search(text):
        handoff(db, conv, lead, "customer_requested_human",
                ack="Sure! A property advisor will get in touch with you shortly. 🙏")
        return
    if option is None and q.get("allow_text") and text.strip() and not reply_id:
        option = typed_answer(lead, q, text)
    if option is None:
        conv.attempts += 1
        if conv.attempts >= MAX_ATTEMPTS:
            handoff(db, conv, lead, "could_not_understand_reply",
                    ack="Thanks! I'll ask our property advisor to help you directly. 🙏")
        else:
            ask_current(db, conv, lead, prefix="Please tap one of the options below 👇\n\n")
        return

    save_requirement(db, lead, q, option, text)
    conv.attempts = 0
    advance(db, conv, lead, qs, option)


def typed_answer(lead: Lead, q: dict[str, Any], text: str) -> dict[str, Any]:
    """Turn a typed reply into an answer for a question that allows typing ("allow_text").

    The customer's own words are saved. On a budget question ("budget_check"), an amount below the
    property's starting price goes to the "low_budget_next" question instead of disqualifying the lead.
    """
    words = re.sub(r"\s+", " ", text).strip()
    answer = {"id": "__typed__", "title": words[:200], "value": "other", "next": q.get("text_next")}
    if q.get("budget_check") and q.get("low_budget_next") and lead.prop and lead.prop.price_min:
        amount = parse_inr(words)
        if amount is not None:
            answer["value"] = f"typed_{amount}"
            if amount < lead.prop.price_min:
                answer["next"] = q["low_budget_next"]
    return answer


END, HANDOFF = "__end__", "__handoff__"


def next_index(qs: list[dict[str, Any]], current: int, option: dict[str, Any]) -> int | str:
    """Where an answer leads: a later question index, END or HANDOFF.

    Options may name a later question in `next`; otherwise the flow moves to the
    following question. Targets must be later questions (validated on save), so a
    flow can never loop and "return to bot" never repeats an answered question.
    """
    target = option.get("next")
    if target in (END, HANDOFF):
        return target
    if target:
        for i, q in enumerate(qs):
            if q["key"] == target and i > current:
                return i
    return current + 1


def send_brochure(db: Session, conv: Conversation, lead: Lead) -> bool:
    """Send the property's brochure as a WhatsApp document (falls back to the card + link)."""
    p = lead.prop
    url = (p.brochure_url or "").strip() if p else ""
    if url.lower().startswith("https://"):
        name = re.sub(r"[^A-Za-z0-9]+", "-", p.name).strip("-") or "Brochure"  # type: ignore[union-attr]
        caption = f"📄 {p.name} brochure"  # type: ignore[union-attr]
        enqueue(db, conv, lead, sender_type="bot", kind="document", body=caption,
                request=whatsapp.document_payload(lead.phone_e164, url, f"{name}-brochure.pdf", caption),
                extra={"brochure": True})
        return True
    card = property_details(lead)
    if card:
        send_bot_text(db, conv, lead, f"Here are the details of *{property_name(lead)}*:\n{card}"
                                      f"\n\nOur team will share the full brochure with you shortly.")
    return False


def advance(db: Session, conv: Conversation, lead: Lead, qs: list[dict[str, Any]], option: dict[str, Any]) -> None:
    if option.get("reply"):
        send_bot_text(db, conv, lead, _fmt(option["reply"], lead))
    if option.get("send_brochure"):
        send_brochure(db, conv, lead)
    nxt = next_index(qs, conv.question_index, option)
    if nxt == HANDOFF:
        conv.question_index = len(qs)
        complete(db, conv, lead, closing=False, notify=False)  # the hand-off below sends the one alert
        handoff(db, conv, lead, f"chose_{option['id']}",
                ack=None if option.get("reply") else "Sure! A property advisor will get in touch with you shortly. 🙏")
        return
    if nxt == END or nxt >= len(qs):
        conv.question_index = len(qs)
        complete(db, conv, lead)
        return
    conv.question_index = nxt
    ask_current(db, conv, lead)


# ---------------------------------------------------------------- agent controls


def takeover(db: Session, conv: Conversation, user: User, expected_version: int) -> None:
    if conv.mode == "human" and conv.assigned_agent_id == user.id:
        return
    if conv.version != expected_version:
        holder = db.get(User, conv.assigned_agent_id) if conv.assigned_agent_id else None
        raise ApiError(409, "conflict", f"Already taken over by {holder.full_name}." if holder and conv.mode == "human"
                       else "This conversation changed. Refresh and try again.")
    res = db.execute(
        update(Conversation)
        .where(Conversation.id == conv.id, Conversation.version == expected_version)
        .values(mode="human", assigned_agent_id=user.id, version=Conversation.version + 1)
    )
    if res.rowcount != 1:
        raise ApiError(409, "conflict", "Someone else changed this conversation. Refresh and try again.")
    # Cancel bot messages still waiting in the outbox.
    db.execute(update(Message).where(Message.conversation_id == conv.id, Message.status == "queued",
                                     Message.sender_type == "bot")
               .values(status="blocked", error_code="human_mode", error_message="Cancelled: agent took over"))
    db.refresh(conv)
    audit.record(db, action="conversation.takeover", entity_type="lead", entity_id=conv.lead_id, actor=user,
                 details={"previous_state": conv.state})


def resume_bot(db: Session, conv: Conversation, lead: Lead, user: User, expected_version: int) -> None:
    res = db.execute(
        update(Conversation)
        .where(Conversation.id == conv.id, Conversation.version == expected_version)
        .values(mode="bot", version=Conversation.version + 1)
    )
    if res.rowcount != 1:
        raise ApiError(409, "conflict", "This conversation changed. Refresh and try again.")
    db.refresh(conv)
    qs = _questions(conv)
    if conv.state in ("handoff", "asking"):
        if conv.question_index < len(qs):
            conv.state = "asking"
            conv.attempts = 0
            if window_open(conv):
                # Continue from where it stopped; answered questions are never asked again.
                ask_current(db, conv, lead, prefix="Let's continue 🙂\n\n")
        else:
            conv.state = "completed"
    audit.record(db, action="conversation.resume_bot", entity_type="lead", entity_id=lead.id, actor=user,
                 details={"state": conv.state, "question_index": conv.question_index})


def agent_send(db: Session, conv: Conversation, lead: Lead, user: User, text: str, key: str | None) -> Message:
    if conv.mode != "human":
        raise ApiError(409, "bot_mode", "Take over the conversation before replying.")
    if lead.consent_status == "opted_out" or is_suppressed(db, lead.phone_e164):
        raise ApiError(409, "opted_out", "This customer opted out. Messages cannot be sent.")
    if window_open(conv):
        m = enqueue(db, conv, lead, sender_type="agent", kind="text", body=text,
                    request=whatsapp.text_payload(lead.phone_e164, text), idempotency_key=key, user=user)
    else:
        # Outside the 24-hour window WhatsApp only accepts templates. If the "agent message"
        # template is approved, the typed text travels inside it; otherwise explain the rule.
        tpl_name = get_settings().whatsapp_agent_template
        try:
            approved = whatsapp.approved_templates()
        except whatsapp.WhatsAppError:
            approved = []
        tpl = next((t for t in approved if t["name"] == tpl_name and t["params"] >= 2), None)
        if tpl is None:
            raise ApiError(409, "window_closed",
                           "The customer hasn't messaged in the last 24 hours, so WhatsApp only allows an approved "
                           "template right now. Send a template, or wait for the 'agent_message' template to be approved.")
        if lead.consent_status != "opted_in":
            raise ApiError(409, "no_consent", "No WhatsApp consent is recorded, so a message cannot be started.")
        # Template variables may not contain new lines, tabs or long runs of spaces.
        flat = re.sub(r"\s+", " ", text).strip()[:900]
        params = [_first_name(lead), flat]
        m = enqueue(db, conv, lead, sender_type="agent", kind="template", body=text,
                    request=whatsapp.template_payload(lead.phone_e164, tpl["name"], tpl["language"], params),
                    idempotency_key=key, user=user, extra={"template": tpl["name"], "via_template": True})
    if m is None:
        raise ApiError(409, "duplicate", "This message was already sent.")
    if lead.status == "new":
        lead.status = "contacted"
    audit.record(db, action="message.agent_send", entity_type="lead", entity_id=lead.id, actor=user)
    return m


def check_can_send_media(db: Session, conv: Conversation, lead: Lead) -> None:
    """Files and voice notes: only after takeover, never after an opt-out, only inside the 24-hour window."""
    if conv.mode != "human":
        raise ApiError(409, "bot_mode", "Take over the conversation before sending files.")
    if lead.consent_status == "opted_out" or is_suppressed(db, lead.phone_e164):
        raise ApiError(409, "opted_out", "This customer opted out. Messages cannot be sent.")
    if not window_open(conv):
        raise ApiError(409, "window_closed",
                       "Files and voice notes can only be sent within 24 hours of the customer's last message. "
                       "Send a template first; you can share files once they reply.")


def agent_send_media(db: Session, conv: Conversation, lead: Lead, user: User, *, kind: str, media_id: str,
                     caption: str, media: dict[str, Any]) -> Message:
    """Queue an already-uploaded file (image / video / audio / document / voice note)."""
    check_can_send_media(db, conv, lead)
    wa_kind = "audio" if kind == "voice" else kind
    request = whatsapp.media_payload(lead.phone_e164, wa_kind, media_id, caption, media.get("name", ""),
                                     voice=kind == "voice")
    label = {"voice": "🎤 Voice note", "audio": "🎵 Audio", "video": "🎬 Video", "image": "📷 Photo"}.get(
        kind, f"📄 {media.get('name', 'Document')}")
    m = enqueue(db, conv, lead, sender_type="agent", kind=kind, body=caption or label, request=request,
                user=user, extra={"media": media})
    if m is None:
        raise ApiError(409, "duplicate", "This file was already sent.")
    if lead.status == "new":
        lead.status = "contacted"
    audit.record(db, action="message.agent_media", entity_type="lead", entity_id=lead.id, actor=user,
                 details={"kind": kind, "size": media.get("size")})
    return m


def resend_voice_as_mp3(db: Session, msg: Message) -> bool:
    """WhatsApp rejected a voice note (Ogg): convert it to MP3 and queue it again, once.

    Returns True when the message was re-queued (the caller should wake the outbox).
    """
    from app.services import media as media_files     # local import: media imports nothing from here

    info = (msg.payload or {}).get("media") or {}
    if msg.kind != "voice" or info.get("mp3_retry") or not info.get("file"):
        return False
    try:
        mp3 = media_files.to_mp3(info["file"])
        media_id = whatsapp.upload_media(str(media_files.media_dir() / mp3), "audio/mpeg", "voice-note.mp3")
    except (ApiError, whatsapp.WhatsAppError):
        return False
    lead = db.get(Lead, db.get(Conversation, msg.conversation_id).lead_id)
    payload = dict(msg.payload)
    payload["request"] = whatsapp.media_payload(lead.phone_e164, "audio", media_id)
    payload["media"] = {**info, "file": mp3, "mime": "audio/mpeg", "name": "voice-note.mp3", "wa_id": media_id,
                        "size": (media_files.media_dir() / mp3).stat().st_size, "mp3_retry": True}
    msg.payload = payload
    msg.status, msg.provider_message_id = "queued", None
    msg.error_code = msg.error_message = None
    msg.next_attempt_at = None
    return True


def agent_send_template(db: Session, conv: Conversation, lead: Lead, user: User, template: dict[str, Any],
                        key: str | None) -> Message:
    """Send an approved template from the CRM. Works even when the 24-hour window is
    closed (that is what templates are for), but still needs consent and no opt-out."""
    if conv.mode != "human":
        raise ApiError(409, "bot_mode", "Take over the conversation before sending.")
    if lead.consent_status == "opted_out" or is_suppressed(db, lead.phone_e164):
        raise ApiError(409, "opted_out", "This customer opted out. Messages cannot be sent.")
    if lead.consent_status != "opted_in":
        raise ApiError(409, "no_consent", "No WhatsApp consent is recorded, so a template cannot be sent.")
    params = [_first_name(lead), property_name(lead)][: template["params"]]
    body = whatsapp.render_template_body(template["body"], params) or f"Template · {template['name']}"
    m = enqueue(db, conv, lead, sender_type="agent", kind="template", body=body,
                request=whatsapp.template_payload(lead.phone_e164, template["name"], template["language"], params),
                idempotency_key=key, user=user,
                extra={"template": template["name"], "options": template.get("buttons", [])})
    if m is None:
        raise ApiError(409, "duplicate", "This message was already sent.")
    audit.record(db, action="message.agent_template", entity_type="lead", entity_id=lead.id, actor=user,
                 details={"template": template["name"]})
    return m


# ---------------------------------------------------------------- dispatch guard


def send_block_reason(db: Session, m: Message, conv: Conversation, lead: Lead) -> str | None:
    """Final check right before a message leaves. Returns a reason to block, or None."""
    if not get_settings().whatsapp_configured:
        return "whatsapp_not_configured"
    confirmation = bool(m.payload.get("opt_out_confirmation"))
    if not confirmation and (lead.consent_status == "opted_out" or is_suppressed(db, lead.phone_e164)):
        return "opted_out"
    if m.sender_type == "bot" and conv.mode == "human":
        return "human_mode"
    if m.kind == "template":
        if lead.consent_status != "opted_in":
            return "no_consent"
    elif not window_open(conv):
        return "window_closed"
    return None
