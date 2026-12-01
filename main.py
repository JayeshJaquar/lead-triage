"""Entry point. Vercel finds this file and serves the FastAPI instance named `app`.

- /api/*  : JSON API (this file)
- /, /ui/*: the HTML dashboard (triage/web.py)
"""

from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse

from triage import web
from triage.pipeline.process import (
    LeadNotSaved,
    build_ingest_response,
    build_processing_response,
    process_lead,
)
from triage.schemas import validate_ingest_body

app = FastAPI(title="Lead Triage")
app.include_router(web.router)


@app.get("/api/health")
def health() -> dict[str, bool]:
    """Tiny check that the server is up. Returns JSON: {"ok": true}."""
    return {"ok": True}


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
    # Duplicate: the original lead's result, plus "duplicate": true so clients can tell.
    # New leads (201) keep the exact spec shape without this key.
    body = {**build_ingest_response(outcome.lead), "duplicate": True}
    return JSONResponse(body, status_code=200, headers=duplicate_header)
