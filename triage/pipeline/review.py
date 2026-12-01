"""Human review: approve (with edits) or reject a lead that is NEEDS_REVIEW.

The status change is atomic: UPDATE ... WHERE status = 'NEEDS_REVIEW'. If two people
(or one double-click) review the same lead at once, only the first one wins, so a
lead can't be approved twice and no second webhook is sent.
"""

import uuid
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from sqlalchemy import func, update
from sqlalchemy.orm import Session

from triage.models import Lead, LeadEvent, LeadStatus
from triage.pipeline.deliver import DeliveryOutcome, deliver_lead
from triage.pipeline.extract import DOMAIN_RE, EMAIL_RE, normalize_domain
from triage.schemas import NULLABLE_FIELDS, ExtractedLead

EDITABLE_FIELDS = (
    "contact_name",
    "email",
    "company_name",
    "company_domain",
    "intent",
    "urgency",
    "budget",
    "summary",
)


class ReviewError(ValueError):
    """The reviewer's edits are invalid (shown to them as-is)."""


@dataclass
class ReviewOutcome:
    ok: bool
    message: str
    delivery: DeliveryOutcome | None = None


def parse_edits(form: dict[str, str], current: dict[str, Any] | None) -> ExtractedLead:
    """Build the edited extraction from the review form, or raise ReviewError.

    The reviewer is now the authority, so edited emails/domains are only checked for
    FORMAT, not against the raw text (unlike the LLM guards).
    """
    data: dict[str, Any] = dict(current or {})
    data.setdefault("confidence_score", 0.0)
    for name in EDITABLE_FIELDS:
        data[name] = (form.get(name) or "").strip()

    if data["email"]:
        data["email"] = data["email"].lower()
        if not EMAIL_RE.fullmatch(data["email"]):
            raise ReviewError(f"{data['email']!r} is not a valid email address")
    if data["company_domain"]:
        data["company_domain"] = normalize_domain(data["company_domain"])
        if not DOMAIN_RE.fullmatch(data["company_domain"]):
            raise ReviewError(f"{data['company_domain']!r} is not a valid domain")

    try:
        edited = ExtractedLead.model_validate(data)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(part) for part in error['loc'])}: {error['msg']}" for error in exc.errors()[:3]
        )
        raise ReviewError(problems) from exc
    missing = [name for name in NULLABLE_FIELDS if getattr(edited, name) is None]
    return edited.model_copy(update={"missing_fields": missing})


def approve_lead(session: Session, lead_id: uuid.UUID, form: dict[str, str]) -> ReviewOutcome:
    lead = session.get(Lead, lead_id)
    if lead is None:
        return ReviewOutcome(False, "lead not found")
    edited = parse_edits(form, lead.extracted).model_dump(mode="json")  # may raise ReviewError
    old = lead.extracted or {}
    changed = {name: [old.get(name), edited[name]] for name in EDITABLE_FIELDS if old.get(name) != edited[name]}

    if not _change_status(session, lead, LeadStatus.APPROVED, "approved by reviewer", extracted=edited):
        return ReviewOutcome(False, "this lead was already reviewed; nothing changed")
    session.add(LeadEvent(lead_id=lead_id, step="review", payload={"action": "approve", "changed": changed}))
    session.commit()

    delivery = deliver_lead(session, lead_id, "approved")
    return ReviewOutcome(True, "approved", delivery)


def reject_lead(session: Session, lead_id: uuid.UUID) -> ReviewOutcome:
    lead = session.get(Lead, lead_id)
    if lead is None:
        return ReviewOutcome(False, "lead not found")
    if not _change_status(session, lead, LeadStatus.REJECTED, "rejected by reviewer"):
        return ReviewOutcome(False, "this lead was already reviewed; nothing changed")
    session.add(LeadEvent(lead_id=lead_id, step="review", payload={"action": "reject"}))
    session.commit()
    return ReviewOutcome(True, "rejected")


def _change_status(
    session: Session,
    lead: Lead,
    new_status: LeadStatus,
    note: str,
    *,
    extracted: dict[str, Any] | None = None,
) -> bool:
    """UPDATE ... WHERE status = 'NEEDS_REVIEW'. True only for the one request that wins."""
    values: dict[str, Any] = {
        "status": new_status,
        "routing_reason": f"{lead.routing_reason}; {note}" if lead.routing_reason else note,
        "updated_at": func.now(),
    }
    if extracted is not None:
        values["extracted"] = extracted
    result = session.execute(
        update(Lead)
        .where(Lead.id == lead.id, Lead.status == LeadStatus.NEEDS_REVIEW)
        .values(**values)
        .execution_options(synchronize_session=False)
    )
    if result.rowcount != 1:
        session.rollback()
        return False
    return True
