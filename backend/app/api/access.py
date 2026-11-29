import uuid

from sqlalchemy import or_, select
from sqlalchemy.orm import Session
from sqlalchemy.sql import Select

from app.core.errors import ApiError
from app.models import Lead, Property, User


def is_manager(user: User) -> bool:
    return user.role in ("admin", "manager")


def scope_leads(stmt: Select, user: User) -> Select:
    """Agents see leads assigned to them plus unassigned ones; managers/admins see all."""
    if is_manager(user):
        return stmt
    return stmt.where(or_(Lead.owner_id == user.id, Lead.owner_id.is_(None)))


def search_leads(stmt: Select, q: str | None) -> Select:
    """Free-text lead search: every word must match the name, email, lead ID, sheet row or property;
    digits also match the phone number (with or without +91 / a leading 0, spaces or dashes)."""
    words = (q or "").split()
    if not words:
        return stmt
    digits = "".join(c for c in q if c.isdigit()).lstrip("0")
    if len(digits) >= 4:
        phone = Lead.phone_e164.like(f"%{digits}%")
        if len(digits) > 10 and digits.startswith("91"):
            phone = or_(phone, Lead.phone_e164.like(f"%{digits[2:]}%"))
        if not any(c.isalpha() for c in q):        # a phone number: don't also require word matches
            return stmt.where(or_(phone, Lead.external_lead_id.ilike(f"%{q.strip()}%")))
    for w in words:
        like = f"%{w.replace('%', '').replace('_', ' ')}%"
        stmt = stmt.where(or_(
            Lead.full_name.ilike(like), Lead.email.ilike(like), Lead.external_lead_id.ilike(like),
            Lead.property_id.in_(select(Property.id).where(Property.name.ilike(like))),
            *([Lead.phone_e164.like(f"%{w.lstrip('+0')}%")] if w.lstrip("+0").isdigit() and len(w) >= 4 else []),
        ))
    return stmt


def get_lead(db: Session, lead_id: uuid.UUID, user: User) -> Lead:
    lead = db.scalar(scope_leads(select(Lead).where(Lead.id == lead_id), user))
    if lead is None:
        raise ApiError(404, "not_found", "Lead not found.")
    return lead


def users_by_id(db: Session) -> dict[uuid.UUID, User]:
    return {u.id: u for u in db.scalars(select(User))}
