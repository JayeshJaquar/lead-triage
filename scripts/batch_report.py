"""Read-only report on one CSV batch: timing, rate limits, fallbacks.

Run from the project root:
    python -m scripts.batch_report <batch_id>
"""

import statistics
import sys
import uuid
from collections import Counter

from sqlalchemy import select
from sqlalchemy.orm import Session

from triage import config
from triage.db import get_engine
from triage.models import Batch, BatchRow, LeadEvent


def main() -> None:
    batch_id = uuid.UUID(sys.argv[1])
    with Session(get_engine()) as session:
        batch = session.get(Batch, batch_id)
        if batch is None:
            sys.exit("batch not found")
        rows = list(session.scalars(select(BatchRow).where(BatchRow.batch_id == batch_id)))
        lead_ids = {row.lead_id for row in rows if row.lead_id and row.status == "DONE"}
        events = list(
            session.scalars(select(LeadEvent).where(LeadEvent.lead_id.in_(lead_ids)).order_by(LeadEvent.id))
        ) if lead_ids else []

    by_lead: dict[uuid.UUID, list[LeadEvent]] = {}
    for event in events:
        by_lead.setdefault(event.lead_id, []).append(event)

    rate_limited_rows = 0
    backoffs = 0
    rate_limited_attempts = 0
    fallbacks = 0
    lead_seconds: list[float] = []
    for lead_events in by_lead.values():
        attempts = [e for e in lead_events if e.step == "extract_attempt"]
        limited = [e for e in attempts if (e.payload or {}).get("outcome") in ("rate_limited", "unavailable")]
        rate_limited_attempts += len(limited)
        backoffs += sum(1 for e in limited if (e.payload or {}).get("backoff_ms"))
        rate_limited_rows += 1 if limited else 0
        summary = next((e for e in lead_events if e.step == "extract"), None)
        if summary is not None and not (summary.payload or {}).get("succeeded", True):
            fallbacks += 1
        received = next((e for e in lead_events if e.step == "received"), None)
        routed = next((e for e in lead_events if e.step in ("route", "pipeline_error")), None)
        if received and routed:
            lead_seconds.append((routed.created_at - received.created_at).total_seconds())

    last_event = max((e.created_at for e in events), default=batch.updated_at)
    print(f"batch {batch_id}  ({batch.filename}, {batch.total_rows} rows, status {batch.status})")
    print(f"settings: TICK_SIZE={config.TICK_SIZE} BATCH_CONCURRENCY={config.BATCH_CONCURRENCY} (local values)")
    print(f"rows by status: {dict(Counter(row.status for row in rows))}")
    print(f"first upload -> last pipeline event: {(last_event - batch.created_at).total_seconds():.0f} s")
    print(f"leads processed: {len(by_lead)}")
    print(f"rows that hit 429/5xx: {rate_limited_rows}  (429/5xx attempts: {rate_limited_attempts}, backoff waits: {backoffs})")
    print(f"rows that ended in regex fallback: {fallbacks}")
    if lead_seconds:
        print(
            f"per-lead pipeline time: avg {statistics.mean(lead_seconds):.1f} s, "
            f"median {statistics.median(lead_seconds):.1f} s, slowest {max(lead_seconds):.1f} s"
        )


if __name__ == "__main__":
    main()
