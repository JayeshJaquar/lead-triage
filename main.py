"""Entry point. Vercel finds this file and serves the FastAPI instance named `app`."""

from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse
from fastapi.templating import Jinja2Templates

# Folder that holds this file. Building paths from here means the app finds its
# templates no matter which directory it is started from (locally or on Vercel).
BASE_DIR = Path(__file__).resolve().parent

app = FastAPI(title="Lead Triage")
templates = Jinja2Templates(directory=BASE_DIR / "triage" / "templates")


@app.get("/", response_class=HTMLResponse)
def home(request: Request) -> HTMLResponse:
    """Render the dashboard page."""
    return templates.TemplateResponse(request, "index.html", {"title": "Lead Triage"})


@app.get("/api/health")
def health() -> dict[str, bool]:
    """Tiny check that the server is up. Returns JSON: {"ok": true}."""
    return {"ok": True}
