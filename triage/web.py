"""The dashboard: HTML pages and HTMX partials.

All routes are plain `def` functions: FastAPI runs them in worker threads, so the
ordinary (sync) database code and asyncio.run() inside the pipeline both work.
Jinja2 escapes everything by default, so lead text can never inject HTML or scripts.
"""

import asyncio
import json
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Form, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates
from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from triage.db import get_engine
from triage.models import Lead, LeadEvent, LeadStatus, WebhookDelivery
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
