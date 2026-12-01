"""Tests for approve / reject. parse_edits needs nothing; the flows use the real DB (RUN_DB_TESTS=1)."""

import os
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from triage.models import Lead, LeadEvent, LeadStatus
from triage.pipeline import review
from triage.pipeline.deliver import DeliveryOutcome
from triage.pipeline.review import ReviewError, approve_lead, parse_edits, reject_lead

CURRENT: dict[str, Any] = {
    "contact_name": None, "email": "doc.rahul99@gmail.com", "company_name": None, "company_domain": None,
    "intent": "SALES", "urgency": "LOW", "budget": None, "summary": "Wants an AI agent for a clinic.",
    "confidence_score": 0.9, "missing_fields": ["contact_name", "company_name", "company_domain", "budget"],
}


def form(**changes: str) -> dict[str, str]:
    base = {
        "contact_name": "", "email": "doc.rahul99@gmail.com", "company_name": "", "company_domain": "",
        "intent": "SALES", "urgency": "LOW", "budget": "", "summary": "Wants an AI agent for a clinic.",
    }
    return {**base, **changes}


# --- parse_edits (no database) ------------------------------------------------------------------------


def test_edits_are_cleaned_and_missing_fields_recomputed() -> None:
    edited = parse_edits(
        form(contact_name="Dr Rahul", company_name="City Clinic", company_domain="https://www.CityClinic.in/about",
             email="  Doc.Rahul99@Gmail.com "),
        CURRENT,
    )
    assert edited.contact_name == "Dr Rahul"
    assert edited.email == "doc.rahul99@gmail.com"
    assert edited.company_domain == "cityclinic.in"
    assert edited.missing_fields == ["budget"]
    assert edited.confidence_score == 0.9  # kept from the original extraction


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"email": "not-an-email"}, "not a valid email"),
        ({"company_domain": "no spaces allowed.com"}, "not a valid domain"),
        ({"intent": "MAYBE"}, "intent"),
        ({"summary": ""}, "summary"),
    ],
)
def test_bad_edits_are_refused(changes: dict[str, str], message: str) -> None:
    with pytest.raises(ReviewError, match=message):
        parse_edits(form(**changes), CURRENT)


# --- Real database ------------------------------------------------------------------------------------------

needs_db = pytest.mark.skipif(
    os.environ.get("RUN_DB_TESTS") != "1", reason="set RUN_DB_TESTS=1 to run against the real database"
)


@pytest.fixture
def review_lead() -> Iterator[uuid.UUID]:
    from triage.db import get_engine

    lead_id = uuid.uuid4()
    with Session(get_engine()) as session:
        session.add(
            Lead(
                id=lead_id, source="form", raw_text=f"pytest review {lead_id}", content_hash=uuid.uuid4().hex,
                status=LeadStatus.NEEDS_REVIEW, extracted=CURRENT, enrichment={},
                routing_reason="free email provider (gmail.com)",
            )
        )
        session.commit()
    yield lead_id
    with Session(get_engine()) as session:
        session.execute(delete(Lead).where(Lead.id == lead_id))
        session.commit()


@pytest.fixture
def deliveries(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    calls: list[str] = []

    def fake_deliver(session: Session, lead_id: uuid.UUID, trigger: str) -> DeliveryOutcome:
        calls.append(trigger)
        return DeliveryOutcome("sent")

    monkeypatch.setattr(review, "deliver_lead", fake_deliver)
    return calls


def fresh(lead_id: uuid.UUID) -> tuple[Lead, list[LeadEvent]]:
    from triage.db import get_engine

    with Session(get_engine(), expire_on_commit=False) as session:
        lead = session.get(Lead, lead_id)
        events = list(session.scalars(select(LeadEvent).where(LeadEvent.lead_id == lead_id)))
    assert lead is not None
    return lead, events


@needs_db
def test_approve_saves_edits_and_delivers_once_even_if_clicked_twice(
    review_lead: uuid.UUID, deliveries: list[str]
) -> None:
    from triage.db import get_engine

    with Session(get_engine(), expire_on_commit=False) as session:
        first = approve_lead(session, review_lead, form(contact_name="Dr Rahul"))
    with Session(get_engine(), expire_on_commit=False) as session:
        second = approve_lead(session, review_lead, form(contact_name="Someone else"))

    assert first.ok and not second.ok
    assert deliveries == ["approved"]  # only one webhook
    lead, events = fresh(review_lead)
    assert lead.status == LeadStatus.APPROVED
    assert lead.extracted["contact_name"] == "Dr Rahul"  # the second edit was not applied
    assert lead.routing_reason.endswith("approved by reviewer")
    (event,) = [event for event in events if event.step == "review"]
    assert event.payload == {"action": "approve", "changed": {"contact_name": [None, "Dr Rahul"]}}


@needs_db
def test_approve_with_real_delivery_sees_the_new_status(
    review_lead: uuid.UUID, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Regression: delivery used the session's stale copy (still NEEDS_REVIEW) and refused to send."""
    from triage.db import get_engine
    from triage.pipeline import deliver

    monkeypatch.setattr(deliver, "get_webhook_url", lambda session: None)  # no network needed
    with Session(get_engine(), expire_on_commit=False) as session:
        outcome = approve_lead(session, review_lead, form())
    assert outcome.ok
    assert outcome.delivery is not None
    assert outcome.delivery.result == "skipped_no_url"  # was "not_deliverable" before the fix
    steps = [event.step for event in fresh(review_lead)[1]]
    assert "deliver" in steps


@needs_db
def test_reject_does_not_deliver(review_lead: uuid.UUID, deliveries: list[str]) -> None:
    from triage.db import get_engine

    with Session(get_engine(), expire_on_commit=False) as session:
        outcome = reject_lead(session, review_lead)
    with Session(get_engine(), expire_on_commit=False) as session:
        again = approve_lead(session, review_lead, form())
    assert outcome.ok and not again.ok
    assert deliveries == []
    assert fresh(review_lead)[0].status == LeadStatus.REJECTED
