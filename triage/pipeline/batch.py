"""Bulk CSV: parse the file, store every row, then process it in small "ticks".

Why ticks (serverless): a Vercel function only lives while it answers one request and must
not keep working afterwards. So nothing processes 100 rows in the background. Instead the
page calls POST /api/batches/{id}/tick every ~2 s; each tick claims a few rows, processes
them, saves the results and returns. All progress lives in the database, so any server
instance can run the next tick, and a crashed tick's rows are simply picked up again.
"""

import asyncio
import csv
import io
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any

from sqlalchemy import and_, func, literal, or_, select, update
from sqlalchemy.orm import Session

from triage import config
from triage.db import get_engine
from triage.models import Batch, BatchRow, BatchStatus, RowStatus
from triage.pipeline.process import process_lead
from triage.schemas import validate_ingest_body

MAX_FILE_BYTES = 1_000_000  # 1 MB
MAX_ROWS = 100
MAX_ATTEMPTS = 3
STALE_AFTER = timedelta(minutes=2)
ALLOWED_CONTENT_TYPES = {"text/csv", "application/vnd.ms-excel", "text/plain", "application/octet-stream", ""}
REQUIRED_COLUMNS = ("source", "raw_text")
KNOWN_COLUMNS = ("source", "raw_text", "external_id")
UNFINISHED = (RowStatus.PENDING, RowStatus.PROCESSING)


class CSVRejected(ValueError):
    """The whole file can't be used (shown to the user as-is)."""


class BatchNotFound(LookupError):
    pass


@dataclass
class ParsedRow:
    row_number: int  # line in the file where this row starts (the header is line 1)
    source: str | None
    raw_text: str | None
    external_id: str | None
    error: str | None  # set -> the row is INVALID and never processed


@dataclass
class ParsedCSV:
    filename: str
    rows: list[ParsedRow]
    ignored_columns: list[str] = field(default_factory=list)


# --- 1. Parsing (pure: no database) -------------------------------------------------------------


def parse_csv(filename: str | None, content_type: str | None, data: bytes) -> ParsedCSV:
    name = (filename or "").strip()
    if not name.lower().endswith(".csv"):
        raise CSVRejected("please upload a .csv file")
    kind = (content_type or "").split(";")[0].strip().lower()
    if kind not in ALLOWED_CONTENT_TYPES:
        raise CSVRejected(f"unsupported file type ({kind}); please upload a .csv file")
    if len(data) > MAX_FILE_BYTES:
        raise CSVRejected("file is larger than 1 MB")
    try:
        text = data.decode("utf-8-sig")  # "-sig" removes the invisible BOM Excel adds
    except UnicodeDecodeError as exc:
        raise CSVRejected("file must be UTF-8 text (in Excel: Save As -> CSV UTF-8)") from exc
    if not text.strip():
        raise CSVRejected("file is empty")

    # newline="" lets the csv module handle line breaks INSIDE quoted cells correctly.
    # strict=True: by default an unclosed quote silently swallows the rest of the file
    # into one cell; strict mode reports it as an error instead.
    reader = csv.reader(io.StringIO(text, newline=""), strict=True)
    try:
        header = next(reader)
    except csv.Error as exc:
        raise CSVRejected(f"malformed CSV in the header: {exc}") from exc
    columns = [cell.strip().lower() for cell in header]
    missing = [name for name in REQUIRED_COLUMNS if name not in columns]
    if missing:
        found = ", ".join(column for column in columns if column) or "none"
        raise CSVRejected(f"missing required column(s): {', '.join(missing)} (found: {found})")
    named = [column for column in columns if column]
    if len(named) != len(set(named)):
        raise CSVRejected("the header has duplicate column names")
    position = {name: columns.index(name) for name in KNOWN_COLUMNS if name in columns}
    ignored = [column for column in named if column not in KNOWN_COLUMNS]

    rows: list[ParsedRow] = []
    last_line = reader.line_num
    while True:
        start_line = last_line + 1
        try:
            cells = next(reader)
        except StopIteration:
            break
        except csv.Error as exc:  # e.g. an unclosed quote, or a cell over the size limit
            raise CSVRejected(f"malformed CSV near line {start_line}: {exc}") from exc
        last_line = reader.line_num
        if not any(cell.strip() for cell in cells):
            continue  # blank row: skip it, don't count it
        rows.append(_parse_row(start_line, cells, columns, position))

    if not rows:
        raise CSVRejected("no data rows found")
    if len(rows) > MAX_ROWS:
        raise CSVRejected(f"too many rows: max {MAX_ROWS}, found {len(rows)}")
    return ParsedCSV(name, rows, ignored)


def _parse_row(line: int, cells: list[str], columns: list[str], position: dict[str, int]) -> ParsedRow:
    def cell(name: str) -> str | None:
        index = position.get(name)
        return cells[index] if index is not None and index < len(cells) else None

    source, raw_text = cell("source"), cell("raw_text")
    external_id = (cell("external_id") or "").strip() or None
    if len(cells) > len(columns):
        return ParsedRow(line, source, raw_text, external_id, f"too many columns ({len(cells)}, expected {len(columns)})")
    if source is None or not source.strip():
        return ParsedRow(line, source, raw_text, external_id, "source is required")  # a required CSV column
    values, error = validate_ingest_body({"source": source, "raw_text": raw_text, "external_id": external_id})
    if error or values is None:
        return ParsedRow(line, source, raw_text, external_id, error)
    return ParsedRow(line, values["source"], values["raw_text"], values["external_id"], None)


# --- 2. Storing -------------------------------------------------------------------------------------


def create_batch(session: Session, parsed: ParsedCSV) -> Batch:
    """One Batch + one BatchRow per row (PENDING, or INVALID with its reason). One commit."""
    batch = Batch(id=uuid.uuid4(), filename=parsed.filename[:255], total_rows=len(parsed.rows))
    pending = sum(1 for row in parsed.rows if row.error is None)
    batch.status = BatchStatus.PROCESSING if pending else BatchStatus.DONE
    session.add(batch)
    session.flush()
    for row in parsed.rows:
        session.add(
            BatchRow(
                batch_id=batch.id,
                row_number=row.row_number,
                source=(row.source or "")[:20] or None,  # bad values are kept (truncated) for the reviewer
                raw_text=row.raw_text,
                external_id=(row.external_id or "")[:255] or None,
                status=RowStatus.INVALID if row.error else RowStatus.PENDING,
                error=row.error,
            )
        )
    session.commit()
    return batch


# --- 3. Claiming rows (safe when ticks overlap) --------------------------------------------------------


def claim_rows(session: Session, batch_id: uuid.UUID, limit: int) -> list[BatchRow]:
    """Atomically take up to `limit` rows for this tick.

    FOR UPDATE SKIP LOCKED: if another tick is claiming at the same moment, each one skips the
    rows the other has locked, so they get DIFFERENT rows and nobody waits.
    """
    stale = func.now() - STALE_AFTER

    # Rows that used all their attempts: give up on them (visible as FAILED, never silently lost).
    session.execute(
        update(BatchRow)
        .where(
            BatchRow.batch_id == batch_id,
            BatchRow.attempts >= MAX_ATTEMPTS,
            or_(
                BatchRow.status == RowStatus.PENDING,
                and_(BatchRow.status == RowStatus.PROCESSING, BatchRow.claimed_at < stale),
            ),
        )
        .values(
            status=RowStatus.FAILED,
            error=literal(f"gave up after {MAX_ATTEMPTS} attempts; last error: ")
            + func.coalesce(BatchRow.error, "none recorded"),
        )
        .execution_options(synchronize_session=False)
    )

    claimable = (
        select(BatchRow.id)
        .where(
            BatchRow.batch_id == batch_id,
            BatchRow.attempts < MAX_ATTEMPTS,
            or_(
                # new rows (never claimed), or rows waiting to retry for 2+ minutes
                and_(
                    BatchRow.status == RowStatus.PENDING,
                    or_(BatchRow.claimed_at.is_(None), BatchRow.claimed_at < stale),
                ),
                # rows whose tick died: still PROCESSING after 2 minutes
                and_(BatchRow.status == RowStatus.PROCESSING, BatchRow.claimed_at < stale),
            ),
        )
        .order_by(BatchRow.row_number)
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    rows = list(
        session.scalars(
            update(BatchRow)
            .where(BatchRow.id.in_(claimable))
            .values(status=RowStatus.PROCESSING, claimed_at=func.now(), attempts=BatchRow.attempts + 1)
            .returning(BatchRow)
            .execution_options(synchronize_session=False)
        )
    )
    session.commit()
    return sorted(rows, key=lambda row: row.row_number)


# --- 4. One tick ----------------------------------------------------------------------------------------


def run_tick(batch_id: uuid.UUID, *, tick_size: int | None = None, concurrency: int | None = None) -> int:
    """Claim and process one slice of rows. Returns how many rows were claimed."""
    with Session(get_engine(), expire_on_commit=False) as session:
        batch = session.get(Batch, batch_id)
        if batch is None:
            raise BatchNotFound(str(batch_id))
        rows = [] if batch.status == BatchStatus.DONE else claim_rows(session, batch_id, tick_size or config.TICK_SIZE)
    if rows:
        # We're in a worker thread with no event loop, so asyncio.run() is fine here.
        asyncio.run(_process_rows(rows, concurrency or config.BATCH_CONCURRENCY))
    _finish_if_done(batch_id)
    return len(rows)


async def _process_rows(rows: list[BatchRow], concurrency: int) -> None:
    """Process rows in parallel, but never more than `concurrency` at once (rate limits)."""
    semaphore = asyncio.Semaphore(concurrency)

    async def one(row: BatchRow) -> None:
        async with semaphore:
            await asyncio.to_thread(_process_row, row)

    await asyncio.gather(*(one(row) for row in rows))


def _process_row(row: BatchRow) -> None:
    """Run one row through the normal pipeline, then record what happened on the row."""

    def link_row_to_lead(lead_id: uuid.UUID) -> None:
        with Session(get_engine()) as session:
            session.execute(
                update(BatchRow).where(BatchRow.id == row.id).values(lead_id=lead_id)
                .execution_options(synchronize_session=False)
            )
            session.commit()

    try:
        outcome = process_lead(
            row.source or "unknown", row.raw_text or "", row.external_id, row.batch_id, on_created=link_row_to_lead
        )
    except Exception as exc:  # e.g. database unavailable: try this row again later
        _update_row(row.id, status=RowStatus.PENDING, error=f"{type(exc).__name__}: {exc}"[:300])
        return

    with Session(get_engine()) as session:
        current = session.get(BatchRow, row.id)
        own_lead = current is not None and current.lead_id == outcome.lead.id
    lead_id = outcome.lead.id

    if outcome.kind == "created" or (outcome.kind == "duplicate" and own_lead):
        _update_row(row.id, status=RowStatus.DONE, lead_id=lead_id, error=None)
    elif outcome.kind == "processing" and own_lead:
        # Our OWN earlier attempt left this lead RECEIVED and it's still fresh. Not a duplicate:
        # wait 2 minutes (claimed_at = now) without using up an attempt; by then the lead is
        # stale and process_lead's takeover finishes it.
        _update_row(
            row.id,
            status=RowStatus.PENDING,
            attempts=BatchRow.attempts - 1,
            claimed_at=func.now(),
            error="this row's lead is still being processed; checking again in 2 minutes",
        )
    else:
        # Same text as another lead (from another row, the form, or the API).
        _update_row(row.id, status=RowStatus.DUPLICATE, lead_id=lead_id, error=None)


def _update_row(row_id: int, **values: Any) -> None:
    with Session(get_engine()) as session:
        session.execute(
            update(BatchRow).where(BatchRow.id == row_id).values(**values)
            .execution_options(synchronize_session=False)
        )
        session.commit()


def _finish_if_done(batch_id: uuid.UUID) -> None:
    with Session(get_engine()) as session:
        unfinished = session.scalar(
            select(func.count()).select_from(BatchRow).where(
                BatchRow.batch_id == batch_id, BatchRow.status.in_(UNFINISHED)
            )
        )
        if unfinished == 0:
            session.execute(
                update(Batch)
                .where(Batch.id == batch_id, Batch.status == BatchStatus.PROCESSING)
                .values(status=BatchStatus.DONE)
                .execution_options(synchronize_session=False)
            )
            session.commit()


# --- 5. Progress (for the page and the JSON API) ----------------------------------------------------------


@dataclass
class BatchProgress:
    batch: Batch
    rows: list[BatchRow]
    counts: dict[str, int]

    @property
    def finished(self) -> bool:
        return self.batch.status == BatchStatus.DONE

    @property
    def completed(self) -> int:
        return sum(count for status, count in self.counts.items() if status not in UNFINISHED)

    @property
    def percent(self) -> int:
        return round(100 * self.completed / self.batch.total_rows) if self.batch.total_rows else 100


def load_progress(session: Session, batch_id: uuid.UUID) -> BatchProgress:
    batch = session.get(Batch, batch_id)
    if batch is None:
        raise BatchNotFound(str(batch_id))
    rows = list(
        session.scalars(select(BatchRow).where(BatchRow.batch_id == batch_id).order_by(BatchRow.row_number))
    )
    counts = {status.value: 0 for status in RowStatus}
    for row in rows:
        counts[row.status] = counts.get(row.status, 0) + 1
    return BatchProgress(batch, rows, counts)


def progress_json(progress: BatchProgress) -> dict[str, Any]:
    return {
        "batch_id": str(progress.batch.id),
        "filename": progress.batch.filename,
        "status": progress.batch.status,
        "total_rows": progress.batch.total_rows,
        "percent": progress.percent,
        "counts": progress.counts,
        "rows": [
            {
                "row_number": row.row_number,
                "status": row.status,
                "lead_id": str(row.lead_id) if row.lead_id else None,
                "attempts": row.attempts,
                "error": row.error,
            }
            for row in progress.rows
        ],
    }
