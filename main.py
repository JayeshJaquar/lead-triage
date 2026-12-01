"""Entry point. Vercel finds this file and serves the FastAPI instance named `app`."""

from pathlib import Path
from typing import Any

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.templating import Jinja2Templates

from triage.pipeline.process import (
    LeadNotSaved,
    build_ingest_response,
    build_processing_response,
    process_lead,
)

# Folder that holds this file. Building paths from here means the app finds its
# templates no matter which directory it is started from (locally or on Vercel).
BASE_DIR = Path(__file__).resolve().parent

app = FastAPI(title="Lead Triage")
templates = Jinja2Templates(directory=BASE_DIR / "triage" / "templates")

ALLOWED_SOURCES = ("dm", "email", "form", "transcript")
MAX_RAW_TEXT_CHARS = 20_000
MAX_EXTERNAL_ID_CHARS = 255


@app.get("/", response_class=HTMLResponse)
def home(request: Request) -> HTMLResponse:
    """Render the dashboard page."""
    return templates.TemplateResponse(request, "index.html", {"title": "Lead Triage"})


@app.get("/api/health")
def health() -> dict[str, bool]:
    """Tiny check that the server is up. Returns JSON: {"ok": true}."""
    return {"ok": True}


# --- POST /api/ingest -------------------------------------------------------------------------


def validate_ingest_body(body: Any) -> tuple[dict[str, Any] | None, str | None]:
    """Check an ingest request by hand. Returns (clean values, None) or (None, error message).

    We don't let FastAPI validate automatically because it answers 422, and the spec
    requires 400 with a clear JSON error.
    """
    if not isinstance(body, dict):
        return None, "request body must be a JSON object"

    raw_text = body.get("raw_text")
    if "raw_text" not in body or raw_text is None:
        return None, "raw_text is required"
    if not isinstance(raw_text, str):
        return None, "raw_text must be a string"
    if not raw_text.strip():
        return None, "raw_text must not be empty"
    if len(raw_text) > MAX_RAW_TEXT_CHARS:
        return None, f"raw_text is too long (max {MAX_RAW_TEXT_CHARS} characters)"

    source = body.get("source")
    if source is None:
        source = "unknown"
    elif not isinstance(source, str) or source.strip().lower() not in ALLOWED_SOURCES:
        return None, f"source must be one of: {', '.join(ALLOWED_SOURCES)}"
    else:
        source = source.strip().lower()

    external_id = body.get("external_id")
    if external_id is not None and (
        not isinstance(external_id, str) or len(external_id) > MAX_EXTERNAL_ID_CHARS
    ):
        return None, f"external_id must be a string of at most {MAX_EXTERNAL_ID_CHARS} characters"

    return {"source": source, "raw_text": raw_text, "external_id": external_id}, None


@app.post("/api/ingest")
async def ingest(request: Request) -> JSONResponse:
    """Public webhook: push one lead into the pipeline (no login, by design)."""
    try:
        body = await request.json()
    except ValueError:  # empty body, broken JSON, or bad text encoding
        return JSONResponse({"error": "request body must be valid JSON"}, status_code=400)

    values, error = validate_ingest_body(body)
    if error or values is None:
        return JSONResponse({"error": error}, status_code=400)

    try:
        # The pipeline is slow, ordinary code: run it in a worker thread so the server
        # can keep answering other requests meanwhile.
        outcome = await run_in_threadpool(
            process_lead, values["source"], values["raw_text"], values["external_id"]
        )
    except LeadNotSaved:
        return JSONResponse(
            {"error": "database unavailable; lead was not saved, please retry"}, status_code=503
        )
    except Exception:
        return JSONResponse({"error": "internal error"}, status_code=500)

    if outcome.kind == "created":
        return JSONResponse(build_ingest_response(outcome.lead), status_code=201)
    duplicate_header = {"X-Duplicate": "true"}
    if outcome.kind == "processing":
        return JSONResponse(
            build_processing_response(outcome.lead), status_code=202, headers=duplicate_header
        )
    return JSONResponse(build_ingest_response(outcome.lead), status_code=200, headers=duplicate_header)
