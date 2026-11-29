"""Alerts to the sales team (email), e.g. when a customer asks for a call or a site visit.

Off unless SMTP is configured (SMTP_HOST, SMTP_FROM, ...). Sending happens in a background thread
so a slow mail server never delays WhatsApp replies; failures are logged, never raised.
"""

import logging
import smtplib
import threading
from email.message import EmailMessage

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models import Lead, User
from app.services import audit

log = logging.getLogger(__name__)


def _recipients(db: Session, lead: Lead) -> list[str]:
    s = get_settings()
    emails = [e.strip() for e in s.sales_alert_emails.split(",") if e.strip()]
    if lead.owner_id:
        owner = db.get(User, lead.owner_id)
        if owner and owner.email and not owner.email.endswith(".local"):
            emails.insert(0, owner.email)
    return list(dict.fromkeys(emails))  # unique, owner first


def _send(to: list[str], subject: str, body: str) -> None:
    s = get_settings()
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = s.smtp_from, ", ".join(to), subject
    msg.set_content(body)
    try:
        with smtplib.SMTP(s.smtp_host, s.smtp_port, timeout=15) as smtp:
            if s.smtp_starttls:
                smtp.starttls()
            if s.smtp_user:
                smtp.login(s.smtp_user, s.smtp_password)
            smtp.send_message(msg)
    except Exception:  # noqa: BLE001 - an alert must never break the conversation
        log.exception("Sales alert email failed")


def notify_sales(db: Session, lead: Lead, headline: str) -> bool:
    """Email the assigned salesperson (and SALES_ALERT_EMAILS). Returns True when an email was queued."""
    s = get_settings()
    if not (s.smtp_host and s.smtp_from):
        return False
    to = _recipients(db, lead)
    if not to:
        return False
    answers = "\n".join(f"  • {r.label}: {r.display}" for r in lead.requirements) or "  (none yet)"
    link = f"{s.public_url.rstrip('/')}/leads/{lead.id}" if s.public_url else ""
    body = (f"{headline}\n\n"
            f"Customer: {lead.full_name}\nWhatsApp: {lead.phone_e164}\n"
            f"Property: {lead.prop.name if lead.prop else '—'}\n"
            f"Priority: {(lead.priority or 'not scored').upper()}\n\nAnswers so far:\n{answers}\n"
            + (f"\nOpen the lead: {link}\n" if link else ""))
    subject = f"[{s.business_name}] {headline} — {lead.full_name}"
    threading.Thread(target=_send, args=(to, subject, body), daemon=True).start()
    audit.record(db, action="lead.sales_alert", entity_type="lead", entity_id=lead.id, system=True,
                 details={"to": len(to), "headline": headline})
    return True
