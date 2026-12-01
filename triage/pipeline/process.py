"""The whole pipeline for one lead: save -> extract -> enrich -> route -> save.

It's ordinary (sync) code. The API runs it in a worker thread so the server stays responsive.
Rules from CLAUDE.md that live here:
  - the lead is saved BEFORE any LLM call, so it can never be lost;
  - every step writes a lead_events row;
  - the same text submitted twice (via any channel) is one lead.
"""

import asyncio
import hashlib
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from triage.db import get_engine
from triage.models import Lead, LeadEvent, LeadStatus
from triage.pipeline.deliver import deliver_lead
from triage.pipeline.enrich import enrich, save_enrichment_event
from triage.pipeline.extract import apply_guards, extract, regex_fallback, save_extraction_events
from triage.pipeline.responses import build_ingest_response, build_processing_response
from triage.pipeline.route import route
from triage.schemas import Enrichment

# Re-exported so existing imports (main.py, tests) keep working.
__all__ = ["LeadNotSaved", "ProcessOutcome", "build_ingest_response", "build_processing_response",
           "content_hash", "process_lead", "try_take_over"]

# A lead stuck in RECEIVED for longer than this was abandoned by a crashed run.
# The pipeline itself is capped at ~35 s, so a lead that's really still running is never this old.
STALE_AFTER = timedelta(minutes=2)

Kind = Literal["created", "duplicate", "processing"]


class LeadNotSaved(Exception):
    """The database failed before the lead could be stored. The caller must retry."""


@dataclass
class ProcessOutcome:
    lead: Lead
    kind: Kind  # created = new lead; duplicate = already known; processing = another request is on it


def content_hash(raw_text: str) -> str:
    """Fingerprint of the text: same words -> same hash, ignoring case and spacing.

    The source (email/form/dm/...) is NOT part of it, so the same lead sent through
    the UI, a CSV and the webhook is recognised as one lead.
    """
    normalized = " ".join(raw_text.lower().split())
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def process_lead(
    source: str,
    raw_text: str,
    external_id: str | None = None,
    batch_id: uuid.UUID | None = None,
    on_created: Callable[[uuid.UUID], None] | None = None,
) -> ProcessOutcome:
    """Run one lead through the pipeline.

    on_created(lead_id) is called right after a NEW lead is saved as RECEIVED and before
    any LLM call. CSV batches use it to link the row to its lead immediately, so a retried
    row can recognise its own unfinished lead (instead of calling it a duplicate).
    """
    with Session(get_engine(), expire_on_commit=False) as session:
        return _process(session, source, raw_text, external_id, batch_id, on_created)


def _process(
    session: Session,
    source: str,
    raw_text: str,
    external_id: str | None,
    batch_id: uuid.UUID | None,
    on_created: Callable[[uuid.UUID], None] | None = None,
) -> ProcessOutcome:
    digest = content_hash(raw_text)

    # Phase 1: find or save the lead. If THIS fails, nothing was stored -> LeadNotSaved.
    try:
        existing = _find(session, digest)
        new_lead = None
        if existing is None:
            new_lead = _insert_received(session, source, raw_text, external_id, batch_id, digest)
            if new_lead is None:
                existing = _find(session, digest)  # an identical request saved it a moment ago
                if existing is None:
                    raise LeadNotSaved("lead vanished after a duplicate-key error")
        if existing is not None:
            session.add(
                LeadEvent(
                    lead_id=existing.id,
                    step="duplicate_submission",
                    payload={"source": source, "external_id": external_id},
                )
            )
            session.commit()
    except SQLAlchemyError as exc:
        session.rollback()
        raise LeadNotSaved("database unavailable") from exc

    # Phase 2: the lead is safely stored. From here on it can't be lost.
    if new_lead is not None:
        if on_created is not None:
            try:
                on_created(new_lead.id)
            except Exception:  # best effort: never block the pipeline for a bookkeeping hook
                pass
        _run_pipeline(session, new_lead)
        return ProcessOutcome(new_lead, "created")
    assert existing is not None
    return _handle_duplicate(session, existing)


def _find(session: Session, digest: str) -> Lead | None:
    return session.scalar(select(Lead).where(Lead.content_hash == digest))


def _insert_received(
    session: Session,
    source: str,
    raw_text: str,
    external_id: str | None,
    batch_id: uuid.UUID | None,
    digest: str,
) -> Lead | None:
    """Save the lead as RECEIVED. Returns None if an identical lead won the race."""
    lead = Lead(
        id=uuid.uuid4(),
        source=source,
        raw_text=raw_text,
        external_id=external_id,
        content_hash=digest,
        status=LeadStatus.RECEIVED,
        batch_id=batch_id,
    )
    session.add(lead)
    session.add(
        LeadEvent(
            lead_id=lead.id,
            step="received",
            payload={
                "source": source,
                "external_id": external_id,
                "chars": len(raw_text),
                "content_hash": digest,
            },
        )
    )
    try:
        session.commit()
    except IntegrityError:
        session.rollback()  # content_hash is unique: someone else saved the same text first
        return None
    return lead


def _handle_duplicate(session: Session, lead: Lead) -> ProcessOutcome:
    if lead.status != LeadStatus.RECEIVED:
        return ProcessOutcome(lead, "duplicate")  # finished earlier: return its result
    # Still RECEIVED: either another request is processing it right now (fresh), or an
    # earlier run crashed (stale). Only a stale lead may be taken over, and only by ONE request.
    if try_take_over(session, lead.id):
        session.add(
            LeadEvent(
                lead_id=lead.id,
                step="takeover",
                payload={"reason": f"stuck in RECEIVED for more than {STALE_AFTER}; re-running"},
            )
        )
        session.commit()
        session.refresh(lead)
        _run_pipeline(session, lead)
        return ProcessOutcome(lead, "duplicate")
    return ProcessOutcome(lead, "processing")


def try_take_over(session: Session, lead_id: uuid.UUID) -> bool:
    """Atomically claim a STALE RECEIVED lead. True only for the single request that wins.

    UPDATE leads SET updated_at = now()
    WHERE id = :id AND status = 'RECEIVED' AND updated_at < now() - interval '2 minutes'

    If two requests try at the same moment, Postgres makes the second UPDATE wait for the
    first to commit, then re-checks the WHERE. updated_at is now fresh, so it matches 0 rows.
    """
    result = session.execute(
        update(Lead)
        .where(
            Lead.id == lead_id,
            Lead.status == LeadStatus.RECEIVED,
            Lead.updated_at < func.now() - STALE_AFTER,
        )
        .values(updated_at=func.now())
        .execution_options(synchronize_session=False)
    )
    session.commit()
    return result.rowcount == 1


def _run_pipeline(session: Session, lead: Lead) -> None:
    """extract -> enrich -> route, saving each step. Never raises for pipeline problems."""
    try:
        extraction = extract(lead.raw_text)
        save_extraction_events(session, lead.id, extraction)
        extracted = extraction.extracted

        # enrich() is async (two checks at once). We're in a worker thread with no
        # event loop of its own, so asyncio.run() is the right way to call it.
        enrichment = asyncio.run(enrich(extracted.email, extracted.company_domain))
        save_enrichment_event(session, lead.id, enrichment)

        decision = route(
            extracted,
            enrichment.enrichment,
            extraction_failed=None if extraction.succeeded else extraction.fallback_reason,
        )
        lead.extracted = extracted.model_dump(mode="json")
        lead.enrichment = enrichment.enrichment.model_dump(mode="json")
        lead.status = decision.status
        lead.routing_reason = decision.routing_reason
        session.add(
            LeadEvent(
                lead_id=lead.id,
                step="route",
                payload={"status": decision.status, "rules": list(decision.rules)},
            )
        )
        session.commit()
    except Exception as exc:  # safety net: the lead is stored, so park it for a human
        session.rollback()
        _mark_pipeline_error(session, lead, exc)
        return

    # Outside the safety net on purpose: a webhook problem must never change the lead's
    # status. deliver_lead() records its own failures and never raises.
    if lead.status == LeadStatus.AUTO_QUALIFIED:
        deliver_lead(session, lead.id, "auto_qualified")
        session.refresh(lead)  # reload in this session before the caller uses it


def _mark_pipeline_error(session: Session, lead: Lead, exc: Exception) -> None:
    session.refresh(lead)
    if lead.extracted is None:
        fallback = apply_guards(regex_fallback(lead.raw_text), lead.raw_text).extracted
        lead.extracted = fallback.model_dump(mode="json")
    if lead.enrichment is None:
        lead.enrichment = Enrichment().model_dump(mode="json")
    lead.status = LeadStatus.NEEDS_REVIEW
    lead.routing_reason = f"pipeline error: {type(exc).__name__}"
    session.add(
        LeadEvent(
            lead_id=lead.id,
            step="pipeline_error",
            payload={"error": type(exc).__name__, "message": str(exc)[:300]},
        )
    )
    session.commit()
