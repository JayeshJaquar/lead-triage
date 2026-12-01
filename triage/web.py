"""The dashboard: HTML pages and HTMX partials.

All routes are plain `def` functions: FastAPI runs them in worker threads, so the
ordinary (sync) database code and asyncio.run() inside the pipeline both work.
Jinja2 escapes everything by default, so lead text can never inject HTML or scripts.
"""

import asyncio
import csv
import io
import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from triage.db import get_engine
from triage.models import Lead, LeadEvent, LeadStatus, WebhookDelivery
from triage.pipeline.batch import (
    MAX_FILE_BYTES,
    BatchNotFound,
    CSVRejected,
    create_batch,
    load_progress,
    parse_csv,
    progress_json,
    run_tick,
)
from triage.pipeline.deliver import (
    InvalidWebhookURL,
    deliver_lead,
    get_webhook_url,
    mask_url,
    needs_retry,
    save_webhook_url,
    validate_webhook_url,
)
from triage.pipeline.process import LeadNotSaved, process_lead
from triage.pipeline.review import ReviewError, approve_lead, reject_lead
from triage.schemas import ALLOWED_SOURCES, Intent, Urgency, validate_ingest_body

router = APIRouter()
templates = Jinja2Templates(directory=Path(__file__).resolve().parent / "templates")

STATUS_TABS = [
    ("ALL", "All"),
    ("AUTO_QUALIFIED", "Auto-Qualified"),
    ("NEEDS_REVIEW", "Needs Review"),
    ("APPROVED", "Approved"),
    ("REJECTED", "Rejected"),
]
TABLE_LIMIT = 100

PRESETS = [
    {
        "label": "Qualified sales lead",
        "source": "email",
        "text": "Hi, I'm Aarav from Northstar Robotics (northstar.ai). Need a custom workflow integration "
        "by next month, budget $12k. Reach me at aarav@northstar.ai",
    },
    {
        "label": "Free email, incomplete",
        "source": "form",
        "text": "hey do u guys build custom ai agents? we might need one for our clinic soon, let me know "
        "pricing. reach me at doc.rahul99@gmail.com",
    },
    {
        "label": "Spam",
        "source": "dm",
        "text": "BUY CHEAP FOLLOWERS NOW CLICK HERE!!!",
    },
]

DELIVERY_MESSAGES = {
    "sent": None,  # filled in from the attempt itself
    "already_delivered": "Already delivered: nothing was sent again.",
    "skipped_no_url": "No webhook URL is configured, so nothing was sent.",
    "not_deliverable": "Only Auto-Qualified or Approved leads are sent to the webhook.",
    "error": "Delivery failed unexpectedly; see the trace below.",
}


# --- Template helpers ---------------------------------------------------------------------------


def _fmt_time(value: datetime | None) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S UTC") if value else ""


def _pretty_json(value: Any) -> str:
    return json.dumps(value, indent=2, ensure_ascii=False, default=str)


templates.env.filters["fmt_time"] = _fmt_time
templates.env.filters["pretty_json"] = _pretty_json
templates.env.globals["mask_url"] = mask_url
templates.env.globals["status_labels"] = {
    "RECEIVED": "Processing",
    "AUTO_QUALIFIED": "Auto-Qualified",
    "NEEDS_REVIEW": "Needs Review",
    "APPROVED": "Approved",
    "REJECTED": "Rejected",
}
# Batch row status -> which badge colour to reuse (green / blue / yellow / red).
templates.env.globals["row_badge"] = {
    "DONE": "APPROVED",
    "DUPLICATE": "RECEIVED",
    "PENDING": "RECEIVED",
    "PROCESSING": "NEEDS_REVIEW",
    "INVALID": "REJECTED",
    "FAILED": "REJECTED",
}


@contextmanager
def _session() -> Iterator[Session]:
    with Session(get_engine(), expire_on_commit=False) as session:
        yield session


def leads_query(status: str) -> Select[tuple[Lead]]:
    """The filtered list, newest first, WITHOUT a limit.

    The table adds .limit(TABLE_LIMIT); the future Export CSV must use this query as-is,
    so it exports the full filtered set, not just what's on screen.
    """
    query = select(Lead).order_by(Lead.created_at.desc())
    if status != "ALL":
        query = query.where(Lead.status == status)
    return query


# --- Pages and partials ---------------------------------------------------------------------------


@router.get("/", response_class=HTMLResponse)
def home(request: Request) -> HTMLResponse:
    """The dashboard. No database access here: the table and settings load themselves via HTMX."""
    return templates.TemplateResponse(
        request,
        "index.html",
        {"title": "Lead Triage", "presets": PRESETS, "sources": ALLOWED_SOURCES},
    )


@router.get("/ui/leads", response_class=HTMLResponse)
def leads_table(request: Request, status: str = "ALL") -> HTMLResponse:
    if status not in {key for key, _ in STATUS_TABS}:
        status = "ALL"
    with _session() as session:
        leads = list(session.scalars(leads_query(status).limit(TABLE_LIMIT)))
    return templates.TemplateResponse(
        request,
        "partials/leads_table.html",
        {"leads": leads, "status": status, "tabs": STATUS_TABS, "limit": TABLE_LIMIT},
    )


@router.get("/ui/leads/{lead_id}", response_class=HTMLResponse)
def lead_detail(request: Request, lead_id: uuid.UUID) -> HTMLResponse:
    return _render_detail(request, lead_id)


def _render_detail(
    request: Request,
    lead_id: uuid.UUID,
    *,
    message: str | None = None,
    error: str | None = None,
    refresh_table: bool = False,
) -> HTMLResponse:
    with _session() as session:
        lead = session.get(Lead, lead_id)
        if lead is None:
            return templates.TemplateResponse(
                request, "partials/message.html", {"error": "Lead not found."}, status_code=404
            )
        events = list(
            session.scalars(select(LeadEvent).where(LeadEvent.lead_id == lead_id).order_by(LeadEvent.id))
        )
        deliveries = list(
            session.scalars(
                select(WebhookDelivery)
                .where(WebhookDelivery.lead_id == lead_id)
                .order_by(WebhookDelivery.attempt)
            )
        )
    response = templates.TemplateResponse(
        request,
        "partials/lead_detail.html",
        detail_context(lead, events, deliveries, message=message, error=error),
    )
    if refresh_table:
        response.headers["HX-Trigger"] = "leads-changed"  # tells the table to reload itself
    return response


def detail_context(
    lead: Lead,
    events: list[LeadEvent],
    deliveries: list[WebhookDelivery],
    *,
    message: str | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    """Everything the detail template needs (also used directly by tests)."""
    return {
        "lead": lead,
        "events": events,
        "deliveries": deliveries,
        "show_retry": needs_retry(lead.status, deliveries),
        "is_review": lead.status == LeadStatus.NEEDS_REVIEW,
        "extracted": lead.extracted or {},
        "intents": [intent.value for intent in Intent],
        "urgencies": [urgency.value for urgency in Urgency],
        "message": message,
        "error": error,
    }


def _message(request: Request, *, error: str | None = None, message: str | None = None) -> HTMLResponse:
    return templates.TemplateResponse(request, "partials/message.html", {"error": error, "message": message})


# --- Actions ----------------------------------------------------------------------------------------


@router.post("/ui/leads", response_class=HTMLResponse)
def submit_lead(
    request: Request,
    raw_text: Annotated[str, Form()] = "",
    source: Annotated[str, Form()] = "email",
) -> HTMLResponse:
    """The intake form. Same validation and pipeline as POST /api/ingest."""
    values, error = validate_ingest_body({"raw_text": raw_text, "source": source})
    if error or values is None:
        return _form_error(request, error or "invalid input")
    try:
        outcome = process_lead(values["source"], values["raw_text"])
    except LeadNotSaved:
        return _form_error(request, "Database unavailable: the lead was not saved. Please try again.")
    messages = {
        "created": "New lead processed.",
        "duplicate": "This exact lead was submitted before: showing the existing one.",
        "processing": "An identical lead is still being processed. Refresh it in a few seconds.",
    }
    return _render_detail(request, outcome.lead.id, message=messages[outcome.kind], refresh_table=True)


def _form_error(request: Request, error: str) -> HTMLResponse:
    """Show the error under the intake form instead of in the detail panel."""
    response = _message(request, error=error)
    response.headers["HX-Retarget"] = "#intake-message"
    response.headers["HX-Reswap"] = "innerHTML"
    return response


@router.post("/ui/leads/{lead_id}/approve", response_class=HTMLResponse)
def approve(
    request: Request,
    lead_id: uuid.UUID,
    contact_name: Annotated[str, Form()] = "",
    email: Annotated[str, Form()] = "",
    company_name: Annotated[str, Form()] = "",
    company_domain: Annotated[str, Form()] = "",
    intent: Annotated[str, Form()] = "",
    urgency: Annotated[str, Form()] = "",
    budget: Annotated[str, Form()] = "",
    summary: Annotated[str, Form()] = "",
) -> HTMLResponse:
    form = {
        "contact_name": contact_name,
        "email": email,
        "company_name": company_name,
        "company_domain": company_domain,
        "intent": intent,
        "urgency": urgency,
        "budget": budget,
        "summary": summary,
    }
    with _session() as session:
        try:
            outcome = approve_lead(session, lead_id, form)
        except ReviewError as exc:
            return _render_detail(request, lead_id, error=f"Not approved: {exc}")
    if not outcome.ok:
        return _render_detail(request, lead_id, error=outcome.message.capitalize() + ".")
    message = "Approved. " + _delivery_message(outcome.delivery.result if outcome.delivery else "error")
    return _render_detail(request, lead_id, message=message, refresh_table=True)


@router.post("/ui/leads/{lead_id}/reject", response_class=HTMLResponse)
def reject(request: Request, lead_id: uuid.UUID) -> HTMLResponse:
    with _session() as session:
        outcome = reject_lead(session, lead_id)
    if not outcome.ok:
        return _render_detail(request, lead_id, error=outcome.message.capitalize() + ".")
    return _render_detail(request, lead_id, message="Rejected.", refresh_table=True)


@router.post("/ui/leads/{lead_id}/retry-webhook", response_class=HTMLResponse)
def retry_webhook(request: Request, lead_id: uuid.UUID) -> HTMLResponse:
    """Server-side safe: deliver_lead locks the lead and re-checks before sending."""
    with _session() as session:
        outcome = deliver_lead(session, lead_id, "retry")
    return _render_detail(request, lead_id, message=_delivery_message(outcome.result))


def _delivery_message(result: str) -> str:
    if result == "sent":
        return "Webhook attempt recorded below."
    return DELIVERY_MESSAGES.get(result) or "Webhook not sent."


# --- Export -----------------------------------------------------------------------------------------

EXPORT_COLUMNS = [
    "lead_id", "created_at", "status", "source", "external_id",
    "contact_name", "email", "company_name", "company_domain", "intent", "urgency", "budget",
    "summary", "confidence_score", "missing_fields",
    "domain_valid", "is_free_email", "website_live", "website_status_code", "website_title", "enrichment_errors",
    "routing_reason", "raw_text",
]
EXTRACTED_COLUMNS = EXPORT_COLUMNS[5:15]
ENRICHMENT_COLUMNS = EXPORT_COLUMNS[15:21]
FORMULA_STARTS = ("=", "+", "-", "@", "\t", "\r")


def safe_cell(value: Any) -> str:
    """Turn a value into CSV text that spreadsheets can't run as a formula.

    Lead text comes from strangers. In Excel/Sheets a cell starting with = + - @ is a
    formula (e.g. =HYPERLINK(...)), so such cells get a leading ' to stay plain text.
    """
    if value is None:
        text = ""
    elif isinstance(value, bool):
        text = "true" if value else "false"
    elif isinstance(value, (list, dict)):
        text = json.dumps(value, ensure_ascii=False)
    elif isinstance(value, datetime):
        text = value.isoformat()
    else:
        text = str(value)
    return "'" + text if text.startswith(FORMULA_STARTS) else text


def _export_row(lead: Lead) -> list[str]:
    extracted = lead.extracted or {}
    enrichment = lead.enrichment or {}
    values: list[Any] = [lead.id, lead.created_at, lead.status, lead.source, lead.external_id]
    values += [extracted.get(name) for name in EXTRACTED_COLUMNS]
    values += [enrichment.get(name) for name in ENRICHMENT_COLUMNS]
    values += [lead.routing_reason, lead.raw_text]
    return [safe_cell(value) for value in values]


def export_lines(status: str) -> Iterator[str]:
    """Yield the CSV one line at a time, reading leads from the database in chunks of 200."""
    buffer = io.StringIO()
    writer = csv.writer(buffer)

    def take() -> str:
        text = buffer.getvalue()
        buffer.seek(0)
        buffer.truncate(0)
        return text

    yield "﻿"  # BOM: makes Excel open the file as UTF-8 (names with accents, Hindi, ...)
    writer.writerow(EXPORT_COLUMNS)
    yield take()
    with _session() as session:
        # The SAME query as the table, but WITHOUT the 100-row limit: the full filtered set.
        for lead in session.scalars(leads_query(status).execution_options(yield_per=200)):
            writer.writerow(_export_row(lead))
            yield take()


@router.get("/api/leads/export")
def export_leads(status: str = "ALL") -> StreamingResponse:
    if status not in {key for key, _ in STATUS_TABS}:
        status = "ALL"
    filename = f"leads-{status.lower()}-{datetime.now(UTC):%Y-%m-%d}.csv"
    return StreamingResponse(
        export_lines(status),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


# --- Bulk CSV ---------------------------------------------------------------------------------------


def _read_upload(file: UploadFile) -> bytes:
    """Read at most 1 MB + 1 byte, so an oversized file is never fully loaded."""
    return file.file.read(MAX_FILE_BYTES + 1)


def _progress_response(request: Request, batch_id: uuid.UUID, *, refresh_table: bool = False) -> HTMLResponse:
    with _session() as session:
        try:
            progress = load_progress(session, batch_id)
        except BatchNotFound:
            return templates.TemplateResponse(
                request, "partials/message.html", {"error": "Batch not found."}, status_code=404
            )
    response = templates.TemplateResponse(request, "partials/batch_progress.html", {"progress": progress})
    if refresh_table:
        response.headers["HX-Trigger"] = "leads-changed"
    return response


@router.post("/ui/batches", response_class=HTMLResponse)
def upload_batch_ui(request: Request, file: Annotated[UploadFile | None, File()] = None) -> HTMLResponse:
    if file is None or not file.filename:
        return _batch_error(request, "Choose a .csv file first.")
    try:
        parsed = parse_csv(file.filename, file.content_type, _read_upload(file))
    except CSVRejected as exc:
        return _batch_error(request, f"File rejected: {exc}")
    with _session() as session:
        batch = create_batch(session, parsed)
    return _progress_response(request, batch.id)


def _batch_error(request: Request, error: str) -> HTMLResponse:
    response = _message(request, error=error)
    response.headers["HX-Retarget"] = "#batch-message"
    response.headers["HX-Reswap"] = "innerHTML"
    return response


@router.post("/api/batches")
def upload_batch_api(file: Annotated[UploadFile | None, File()] = None) -> JSONResponse:
    """JSON version for scripts: curl -F "file=@leads.csv" .../api/batches"""
    if file is None or not file.filename:
        return JSONResponse({"error": "send the CSV as a multipart field named 'file'"}, status_code=400)
    try:
        parsed = parse_csv(file.filename, file.content_type, _read_upload(file))
    except CSVRejected as exc:
        return JSONResponse({"error": str(exc)}, status_code=400)
    with _session() as session:
        batch = create_batch(session, parsed)
    invalid = sum(1 for row in parsed.rows if row.error)
    return JSONResponse(
        {
            "batch_id": str(batch.id),
            "total_rows": batch.total_rows,
            "invalid_rows": invalid,
            "ignored_columns": parsed.ignored_columns,
            "tick_url": f"/api/batches/{batch.id}/tick",
            "status_url": f"/api/batches/{batch.id}",
        },
        status_code=201,
    )


@router.post("/api/batches/{batch_id}/tick", response_class=HTMLResponse)
def tick_batch(request: Request, batch_id: uuid.UUID) -> HTMLResponse:
    """Process one slice of the batch and return the updated progress panel."""
    try:
        claimed = run_tick(batch_id)
    except BatchNotFound:
        return templates.TemplateResponse(
            request, "partials/message.html", {"error": "Batch not found."}, status_code=404
        )
    return _progress_response(request, batch_id, refresh_table=claimed > 0)


@router.get("/api/batches/{batch_id}")
def batch_status(batch_id: uuid.UUID) -> JSONResponse:
    with _session() as session:
        try:
            progress = load_progress(session, batch_id)
        except BatchNotFound:
            return JSONResponse({"error": "batch not found"}, status_code=404)
    return JSONResponse(progress_json(progress))


@router.get("/ui/batches/{batch_id}", response_class=HTMLResponse)
def batch_progress_ui(request: Request, batch_id: uuid.UUID) -> HTMLResponse:
    return _progress_response(request, batch_id)


@router.get("/batches/{batch_id}", response_class=HTMLResponse)
def batch_page(request: Request, batch_id: uuid.UUID) -> HTMLResponse:
    """A bookmarkable page for one batch: reopening it resumes the ticks (resumable)."""
    return templates.TemplateResponse(request, "batch.html", {"title": "Batch", "batch_id": batch_id})


# --- Settings -------------------------------------------------------------------------------------


@router.get("/ui/settings/webhook", response_class=HTMLResponse)
def webhook_settings(request: Request) -> HTMLResponse:
    with _session() as session:
        current = get_webhook_url(session)
    return templates.TemplateResponse(request, "partials/settings.html", {"current": mask_url(current)})


@router.post("/ui/settings/webhook", response_class=HTMLResponse)
def save_webhook_settings(request: Request, url: Annotated[str, Form()] = "") -> HTMLResponse:
    context: dict[str, Any] = {}
    with _session() as session:
        if not url.strip():
            save_webhook_url(session, None)
            context["message"] = "Webhook URL cleared."
        else:
            try:
                clean = asyncio.run(validate_webhook_url(url))
            except InvalidWebhookURL as exc:
                context["error"] = f"Not saved: {exc}"
            else:
                save_webhook_url(session, clean)
                context["message"] = f"Saved: {mask_url(clean)}"
        context["current"] = mask_url(get_webhook_url(session))
    return templates.TemplateResponse(request, "partials/settings.html", context)
