"""Tests for the pipeline.

The first tests need nothing. The ones marked `needs_db` use the REAL Neon database
(with extract/enrich faked) and only run when you ask for them:

    RUN_DB_TESTS=1 pytest tests/test_process.py

They create their own leads with random text and delete them afterwards.
"""

import os
import threading
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from triage.models import Lead, LeadEvent, LeadStatus
from triage.pipeline import process
from triage.pipeline.enrich import EnrichmentResult
from triage.pipeline.extract import Attempt, ExtractionResult
from triage.pipeline.process import build_ingest_response, content_hash, process_lead, try_take_over
from triage.schemas import Enrichment, ExtractedLead

needs_db = pytest.mark.skipif(
    os.environ.get("RUN_DB_TESTS") != "1", reason="set RUN_DB_TESTS=1 to run against the real database"
)


# --- No database needed ----------------------------------------------------------------------


def test_content_hash_ignores_case_and_spacing() -> None:
    assert content_hash("Hi  there\nBob") == content_hash("  hi there bob ")


def test_content_hash_differs_for_different_text() -> None:
    assert content_hash("hi bob") != content_hash("hi rob")


def test_build_ingest_response_shape() -> None:
    lead = Lead(
        id=uuid.uuid4(), source="email", raw_text="x", content_hash="h", status=LeadStatus.REJECTED,
        extracted=None, enrichment=None, routing_reason="intent is SPAM (confidence 1.00)",
    )
    data = build_ingest_response(lead)
    assert list(data) == ["lead_id", "status", "extracted", "enrichment", "routing_reason"]
    assert data["status"] == "REJECTED"
    assert data["enrichment"]["domain_valid"] is False  # None -> false in the API view


def test_response_keys_are_in_spec_order_even_if_stored_scrambled() -> None:
    # Postgres JSONB returns keys in its own order (shortest first); the API must not.
    scrambled = {
        "email": "a@acme.io", "budget": None, "intent": "SALES", "summary": "s", "urgency": "LOW",
        "company_name": "Acme", "contact_name": "A", "company_domain": "acme.io",
        "missing_fields": ["budget"], "confidence_score": 0.9,
    }
    lead = Lead(
        id=uuid.uuid4(), source="email", raw_text="x", content_hash="h", status=LeadStatus.NEEDS_REVIEW,
        extracted=scrambled, enrichment={"website_live": True, "domain_valid": False}, routing_reason="r",
    )
    data = build_ingest_response(lead)
    assert list(data["extracted"]) == [
        "contact_name", "email", "company_name", "company_domain", "intent", "urgency",
        "budget", "summary", "confidence_score", "missing_fields",
    ]
    assert list(data["enrichment"]) == [
        "domain_valid", "is_free_email", "website_live", "website_status_code",
        "website_title", "enrichment_errors",
    ]


# --- Real database ----------------------------------------------------------------------------------

GOOD = ExtractedLead(
    contact_name="Test", email="test@acme.io", company_name="Acme", company_domain="acme.io",
    intent="SALES", urgency="HIGH", budget=None, summary="Wants a demo.", confidence_score=0.9,
)


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Fake extract + enrich + webhook (no LLM, no network) and count calls.

    Set fakes["extracted"] in a test to change what the fake LLM "returns".
    """
    state: dict[str, Any] = {"extract": 0, "deliver": [], "extracted": GOOD}

    def fake_extract(raw_text: str) -> ExtractionResult:
        state["extract"] += 1
        return ExtractionResult(
            extracted=state["extracted"], succeeded=True, provider="fake", model="fake", fallback_reason=None,
            attempts=[Attempt("fake", "fake", 1, "ok", 5)],
        )

    async def fake_enrich(email: str | None, domain: str | None) -> EnrichmentResult:
        enrichment = Enrichment(domain_valid=True, is_free_email=False, website_live=True, website_status_code=200)
        return EnrichmentResult(enrichment, {"mx": None, "website": None}, 3)

    def fake_deliver(session: Session, lead_id: uuid.UUID, trigger: str) -> None:
        state["deliver"].append(trigger)

    monkeypatch.setattr(process, "extract", fake_extract)
    monkeypatch.setattr(process, "enrich", fake_enrich)
    monkeypatch.setattr(process, "deliver_lead", fake_deliver)
    return state


@pytest.fixture
def db() -> Iterator[Session]:
    from triage.db import get_engine

    with Session(get_engine(), expire_on_commit=False) as session:
        yield session


@pytest.fixture
def unique_text(db: Session) -> Iterator[str]:
    """A lead text nobody else uses. Its lead (and events, via CASCADE) are deleted afterwards."""
    text = f"Pytest lead {uuid.uuid4()} - please build us a portal, mail test@acme.io"
    yield text
    db.rollback()
    db.execute(delete(Lead).where(Lead.content_hash == content_hash(text)))
    db.commit()


def steps_for(db: Session, lead_id: uuid.UUID) -> list[str]:
    db.expire_all()
    return list(db.scalars(select(LeadEvent.step).where(LeadEvent.lead_id == lead_id).order_by(LeadEvent.id)))


def insert_received(db: Session, text: str, age: timedelta) -> Lead:
    lead = Lead(
        id=uuid.uuid4(), source="email", raw_text=text, content_hash=content_hash(text),
        status=LeadStatus.RECEIVED,
    )
    db.add(lead)
    db.commit()
    db.execute(update(Lead).where(Lead.id == lead.id).values(updated_at=func.now() - age))
    db.commit()
    return lead


@needs_db
def test_new_lead_runs_full_pipeline_then_duplicate(fakes: dict[str, int], db: Session, unique_text: str) -> None:
    first = process_lead("email", unique_text)
    assert first.kind == "created"
    assert first.lead.status == LeadStatus.AUTO_QUALIFIED
    assert steps_for(db, first.lead.id) == ["received", "extract_attempt", "extract", "enrich", "route"]

    again = process_lead("form", unique_text.upper())  # same text, different case and channel
    assert again.kind == "duplicate"
    assert again.lead.id == first.lead.id
    assert steps_for(db, first.lead.id)[-1] == "duplicate_submission"
    assert fakes["extract"] == 1  # not processed twice


@needs_db
def test_only_auto_qualified_leads_trigger_the_webhook(
    fakes: dict[str, Any], db: Session, unique_text: str
) -> None:
    fakes["extracted"] = GOOD.model_copy(update={"confidence_score": 0.5})  # -> NEEDS_REVIEW
    review = process_lead("email", unique_text)
    assert review.lead.status == LeadStatus.NEEDS_REVIEW
    assert fakes["deliver"] == []


@needs_db
def test_auto_qualified_lead_triggers_the_webhook_once(
    fakes: dict[str, Any], db: Session, unique_text: str
) -> None:
    outcome = process_lead("email", unique_text)
    assert outcome.lead.status == LeadStatus.AUTO_QUALIFIED
    assert fakes["deliver"] == ["auto_qualified"]
    process_lead("email", unique_text)  # duplicate: not sent again
    assert fakes["deliver"] == ["auto_qualified"]


@needs_db
def test_fresh_received_duplicate_is_left_alone(fakes: dict[str, int], db: Session, unique_text: str) -> None:
    lead = insert_received(db, unique_text, age=timedelta(seconds=0))
    outcome = process_lead("email", unique_text)
    assert outcome.kind == "processing"
    assert outcome.lead.id == lead.id
    assert fakes["extract"] == 0


@needs_db
def test_stale_received_duplicate_is_taken_over_and_rerun(
    fakes: dict[str, int], db: Session, unique_text: str
) -> None:
    lead = insert_received(db, unique_text, age=timedelta(minutes=5))
    outcome = process_lead("email", unique_text)
    assert outcome.kind == "duplicate"
    assert fakes["extract"] == 1
    assert outcome.lead.status == LeadStatus.AUTO_QUALIFIED
    assert "takeover" in steps_for(db, lead.id)


@needs_db
def test_two_racing_takeovers_only_one_wins(db: Session, unique_text: str) -> None:
    from triage.db import get_engine

    lead = insert_received(db, unique_text, age=timedelta(minutes=5))
    barrier = threading.Barrier(2)
    results: list[bool] = []
    errors: list[BaseException] = []

    def contender() -> None:
        try:
            with Session(get_engine()) as session:
                barrier.wait()  # both threads start the UPDATE at the same moment
                results.append(try_take_over(session, lead.id))
        except BaseException as exc:  # surface thread errors in the test
            errors.append(exc)

    threads = [threading.Thread(target=contender) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert not errors
    assert sorted(results) == [False, True]
