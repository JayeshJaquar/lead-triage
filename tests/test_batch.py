"""Tests for bulk CSV: parsing (pure), concurrency (fake), and claiming/ticks (real DB, opt-in)."""

import asyncio
import os
import threading
import time
import uuid
from collections.abc import Iterator
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import delete, func, select, update
from sqlalchemy.orm import Session

from triage.models import Batch, BatchRow, BatchStatus, Lead, LeadStatus, RowStatus
from triage.pipeline import batch as batch_module
from triage.pipeline import process
from triage.pipeline.batch import CSVRejected, ParsedCSV, ParsedRow, claim_rows, create_batch, parse_csv, run_tick
from triage.pipeline.enrich import EnrichmentResult
from triage.pipeline.extract import Attempt, ExtractionResult
from triage.pipeline.process import content_hash
from triage.schemas import Enrichment, ExtractedLead


def parse(text: str, name: str = "leads.csv", content_type: str = "text/csv") -> ParsedCSV:
    return parse_csv(name, content_type, text.encode("utf-8"))


# --- Parsing (no database) -------------------------------------------------------------------------


def test_bom_and_quoted_newlines() -> None:
    data = '﻿source,raw_text,external_id\nemail,"line one\nline two, with a comma",A-1\n'.encode()
    (row,) = parse_csv("x.csv", "text/csv", data).rows
    assert row.raw_text == "line one\nline two, with a comma"
    assert (row.source, row.external_id, row.error, row.row_number) == ("email", "A-1", None, 2)


def test_headers_ignore_case_spaces_and_order() -> None:
    (row,) = parse(" RAW_TEXT , Source \nhello there,FORM\n").rows
    assert (row.source, row.raw_text, row.error) == ("form", "hello there", None)


def test_missing_required_header_rejects_file() -> None:
    with pytest.raises(CSVRejected, match=r"missing required column\(s\): raw_text \(found: source, text\)"):
        parse("source,text\nemail,hi\n")


def test_blank_rows_are_skipped_and_line_numbers_kept() -> None:
    rows = parse("source,raw_text\n\nemail,first\n,\n  ,  \nform,second\n").rows
    assert [(row.row_number, row.raw_text) for row in rows] == [(3, "first"), (6, "second")]


def test_more_than_100_rows_rejected() -> None:
    body = "".join(f"email,lead number {i}\n" for i in range(101))
    with pytest.raises(CSVRejected, match="max 100, found 101"):
        parse("source,raw_text\n" + body)


def test_100_rows_accepted() -> None:
    body = "".join(f"email,lead number {i}\n" for i in range(100))
    assert len(parse("source,raw_text\n" + body).rows) == 100


def test_file_over_1mb_rejected() -> None:
    with pytest.raises(CSVRejected, match="larger than 1 MB"):
        parse_csv("big.csv", "text/csv", b"source,raw_text\n" + b"x" * 1_000_001)


def test_non_utf8_rejected() -> None:
    with pytest.raises(CSVRejected, match="UTF-8"):
        parse_csv("x.csv", "text/csv", "source,raw_text\nemail,café".encode("latin-1"))


@pytest.mark.parametrize(("name", "content_type"), [("leads.xlsx", "text/csv"), ("leads.csv", "application/json")])
def test_wrong_file_type_rejected(name: str, content_type: str) -> None:
    with pytest.raises(CSVRejected):
        parse_csv(name, content_type, b"source,raw_text\nemail,hi\n")


def test_unclosed_quote_reports_line() -> None:
    with pytest.raises(CSVRejected, match="malformed CSV near line 3: unexpected end of data"):
        parse('source,raw_text\nemail,fine\nemail,"never closed\nmore text\n')


def test_stray_quote_is_rejected() -> None:
    with pytest.raises(CSVRejected, match="malformed CSV near line 2"):
        parse('source,raw_text\nemail,"closed" then junk\n')


@pytest.mark.parametrize("text", ["", "   \n", "source,raw_text\n\n,\n"])
def test_empty_files_rejected(text: str) -> None:
    with pytest.raises(CSVRejected):
        parse(text)


def test_bad_rows_are_isolated_not_fatal() -> None:
    rows = parse(
        "source,raw_text,external_id\n"
        "email,good lead,\n"
        "fax,bad source,\n"
        "email,,\n"
        ",no source,\n"
        "email,too,many,columns\n"
    ).rows
    assert [row.error for row in rows] == [
        None,
        "source must be one of: dm, email, form, transcript",
        "raw_text must not be empty",
        "source is required",
        "too many columns (4, expected 3)",
    ]
    assert rows[0].external_id is None  # empty cell -> None


def test_external_id_column_is_optional_and_extra_columns_ignored() -> None:
    parsed = parse("source,raw_text,notes\ndm,hello,ignore me\n")
    assert parsed.rows[0].external_id is None and parsed.rows[0].error is None
    assert parsed.ignored_columns == ["notes"]


# --- Concurrency limit (no database) --------------------------------------------------------------------


def test_never_more_than_concurrency_rows_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    active = peak = 0
    lock = threading.Lock()

    def fake_process_row(row: BatchRow) -> None:
        nonlocal active, peak
        with lock:
            active += 1
            peak = max(peak, active)
        time.sleep(0.05)
        with lock:
            active -= 1

    monkeypatch.setattr(batch_module, "_process_row", fake_process_row)
    asyncio.run(batch_module._process_rows([BatchRow(id=i, row_number=i) for i in range(6)], 3))
    assert peak == 3


# --- Real database ------------------------------------------------------------------------------------------

needs_db = pytest.mark.skipif(
    os.environ.get("RUN_DB_TESTS") != "1", reason="set RUN_DB_TESTS=1 to run against the real database"
)

GOOD = ExtractedLead(
    contact_name="Test", email="test@acme.io", company_name="Acme", company_domain="acme.io",
    intent="SALES", urgency="HIGH", budget=None, summary="Wants a demo.", confidence_score=0.9,
)


def engine() -> Any:
    from triage.db import get_engine

    return get_engine()


@pytest.fixture
def fakes(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """No LLM, no network, no webhooks. Records, for each extract call, whether its row was already linked."""
    state: dict[str, Any] = {"extract": 0, "row_linked_before_extract": []}

    def fake_extract(raw_text: str) -> ExtractionResult:
        state["extract"] += 1
        with Session(engine()) as session:
            linked = session.scalar(
                select(BatchRow.lead_id).where(BatchRow.raw_text == raw_text).order_by(BatchRow.id.desc()).limit(1)
            )
        state["row_linked_before_extract"].append(linked is not None)
        return ExtractionResult(
            extracted=GOOD, succeeded=True, provider="fake", model="fake", fallback_reason=None,
            attempts=[Attempt("fake", "fake", 1, "ok", 1)],
        )

    async def fake_enrich(email: str | None, domain: str | None) -> EnrichmentResult:
        return EnrichmentResult(Enrichment(domain_valid=True, is_free_email=False, website_live=True), {}, 1)

    monkeypatch.setattr(process, "extract", fake_extract)
    monkeypatch.setattr(process, "enrich", fake_enrich)
    monkeypatch.setattr(process, "deliver_lead", lambda *args, **kwargs: None)
    return state


@pytest.fixture
def make_batch() -> Iterator[Any]:
    """Create batches of unique texts; delete them (and their leads) afterwards."""
    created: list[uuid.UUID] = []
    texts: list[str] = []

    def make(n: int = 0, *, texts_override: list[str] | None = None) -> tuple[uuid.UUID, list[str]]:
        run = uuid.uuid4().hex[:8]
        rows_text = texts_override or [f"pytest batch {run} lead {i}: please build us a portal" for i in range(n)]
        texts.extend(rows_text)
        parsed = ParsedCSV("test.csv", [ParsedRow(i + 2, "email", t, None, None) for i, t in enumerate(rows_text)])
        with Session(engine(), expire_on_commit=False) as session:
            batch = create_batch(session, parsed)
        created.append(batch.id)
        return batch.id, rows_text

    yield make
    with Session(engine()) as session:
        session.execute(delete(Lead).where(Lead.content_hash.in_([content_hash(t) for t in texts])))
        session.execute(delete(Batch).where(Batch.id.in_(created)))  # CASCADE removes the rows
        session.commit()


def rows_of(batch_id: uuid.UUID) -> list[BatchRow]:
    with Session(engine(), expire_on_commit=False) as session:
        return list(session.scalars(select(BatchRow).where(BatchRow.batch_id == batch_id).order_by(BatchRow.row_number)))


def set_rows(batch_id: uuid.UUID, **values: Any) -> None:
    with Session(engine()) as session:
        session.execute(update(BatchRow).where(BatchRow.batch_id == batch_id).values(**values))
        session.commit()


@needs_db
def test_claim_takes_at_most_limit_in_file_order(make_batch: Any) -> None:
    batch_id, _ = make_batch(8)
    with Session(engine(), expire_on_commit=False) as session:
        claimed = claim_rows(session, batch_id, 6)
    assert [row.row_number for row in claimed] == [2, 3, 4, 5, 6, 7]
    assert all(row.status == RowStatus.PROCESSING and row.attempts == 1 for row in claimed)


@needs_db
def test_two_ticks_at_once_get_different_rows(make_batch: Any) -> None:
    batch_id, _ = make_batch(10)
    barrier = threading.Barrier(2)
    claimed: list[list[int]] = []

    def claimer() -> None:
        with Session(engine(), expire_on_commit=False) as session:
            barrier.wait()
            claimed.append([row.id for row in claim_rows(session, batch_id, 6)])

    threads = [threading.Thread(target=claimer) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    first, second = claimed
    assert not set(first) & set(second)  # no row claimed twice
    assert len(first) + len(second) == 10


@needs_db
def test_stale_processing_rows_are_reclaimed(make_batch: Any) -> None:
    batch_id, _ = make_batch(2)
    with Session(engine(), expire_on_commit=False) as session:
        claim_rows(session, batch_id, 6)
        assert claim_rows(session, batch_id, 6) == []  # still fresh: nothing to take
    set_rows(batch_id, claimed_at=func.now() - timedelta(minutes=3))  # that tick "died"
    with Session(engine(), expire_on_commit=False) as session:
        again = claim_rows(session, batch_id, 6)
    assert [row.attempts for row in again] == [2, 2]


@needs_db
def test_rows_out_of_attempts_become_failed(make_batch: Any) -> None:
    batch_id, _ = make_batch(1)
    set_rows(batch_id, attempts=3, error="ConnectionError: db down")
    with Session(engine(), expire_on_commit=False) as session:
        assert claim_rows(session, batch_id, 6) == []
    (row,) = rows_of(batch_id)
    assert row.status == RowStatus.FAILED
    assert row.error == "gave up after 3 attempts; last error: ConnectionError: db down"


@needs_db
def test_full_tick_marks_done_and_duplicates_and_finishes_batch(fakes: dict[str, Any], make_batch: Any) -> None:
    run = uuid.uuid4().hex[:8]
    first = f"pytest tick {run}: we need a CRM integration"
    second = f"pytest tick {run}: unrelated request for an app"
    batch_id, _ = make_batch(texts_override=[first, second, first.upper()])  # 3rd duplicates the 1st
    for _ in range(5):
        if run_tick(batch_id) == 0:
            break
    rows = rows_of(batch_id)
    assert sorted(row.status for row in rows) == ["DONE", "DONE", "DUPLICATE"]
    by_text = {row.raw_text: row for row in rows}
    assert by_text[first].lead_id == by_text[first.upper()].lead_id or by_text[first].status == "DUPLICATE"
    assert all(fakes["row_linked_before_extract"])  # on_created linked each row before the LLM ran
    with Session(engine()) as session:
        assert session.get(Batch, batch_id).status == BatchStatus.DONE


@needs_db
def test_own_unfinished_lead_is_not_called_a_duplicate(fakes: dict[str, Any], make_batch: Any) -> None:
    """The exact sequence: a retried row finds ITS OWN lead still RECEIVED."""
    batch_id, (text,) = make_batch(1)
    # 1. An earlier attempt saved the lead (RECEIVED, fresh), linked it, then died.
    lead_id = uuid.uuid4()
    with Session(engine()) as session:
        session.add(Lead(id=lead_id, source="email", raw_text=text, content_hash=content_hash(text),
                         status=LeadStatus.RECEIVED, batch_id=batch_id))
        session.commit()
    set_rows(batch_id, lead_id=lead_id, status=RowStatus.PENDING, attempts=1,
             claimed_at=func.now() - timedelta(minutes=3))

    # 2. Tick: "processing", but it's our own lead -> PENDING again, attempt not used up, not DUPLICATE.
    assert run_tick(batch_id) == 1
    (row,) = rows_of(batch_id)
    assert row.status == RowStatus.PENDING
    assert row.attempts == 1
    assert row.lead_id == lead_id
    assert "still being processed" in (row.error or "")
    assert fakes["extract"] == 0

    # 3. An immediate second tick claims nothing (the row waits 2 minutes).
    assert run_tick(batch_id) == 0

    # 4. Two minutes later: the lead is stale, so the row is claimable and the takeover can run.
    with Session(engine()) as session:
        session.execute(update(Lead).where(Lead.id == lead_id).values(updated_at=func.now() - timedelta(minutes=3)))
        session.commit()
    set_rows(batch_id, claimed_at=func.now() - timedelta(minutes=3))

    # 5. Tick: takeover re-runs the pipeline -> the row is DONE with the SAME lead.
    assert run_tick(batch_id) == 1
    (row,) = rows_of(batch_id)
    assert row.status == RowStatus.DONE
    assert row.lead_id == lead_id
    assert fakes["extract"] == 1
    with Session(engine()) as session:
        assert session.get(Lead, lead_id).status != LeadStatus.RECEIVED


@needs_db
def test_same_text_running_elsewhere_is_a_duplicate(fakes: dict[str, Any], make_batch: Any) -> None:
    batch_id, (text,) = make_batch(1)
    other_lead = uuid.uuid4()  # e.g. the same text is being processed via the API right now
    with Session(engine()) as session:
        session.add(Lead(id=other_lead, source="dm", raw_text=text, content_hash=content_hash(text),
                         status=LeadStatus.RECEIVED))
        session.commit()
    run_tick(batch_id)
    (row,) = rows_of(batch_id)
    assert row.status == RowStatus.DUPLICATE
    assert row.lead_id == other_lead
    assert fakes["extract"] == 0
