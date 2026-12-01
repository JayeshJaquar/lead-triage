"""Tests for the dashboard. The database is replaced by a tiny fake session."""

import re
import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

from main import app
from triage import web
from triage.models import Lead, LeadEvent, LeadStatus, WebhookDelivery
from triage.pipeline.deliver import DeliveryOutcome
from triage.pipeline.process import ProcessOutcome
from triage.pipeline.review import ReviewError

client = TestClient(app)

EXTRACTED: dict[str, Any] = {
    "contact_name": None, "email": "doc.rahul99@gmail.com", "company_name": None, "company_domain": None,
    "intent": "SALES", "urgency": "LOW", "budget": None, "summary": "Wants an AI agent.",
    "confidence_score": 0.9, "missing_fields": ["contact_name", "company_name", "company_domain", "budget"],
}
SECRET_URL = "https://discord.com/api/webhooks/123/SECRET-TOKEN"


def make_lead(status: str = "NEEDS_REVIEW", raw_text: str = "hello there") -> Lead:
    return Lead(
        id=uuid.uuid4(), source="form", raw_text=raw_text, content_hash="h", status=status,
        extracted=EXTRACTED, enrichment={"domain_valid": True, "is_free_email": True},
        routing_reason="free email provider (gmail.com)",
    )


def delivery(number: int, success: bool) -> WebhookDelivery:
    return WebhookDelivery(
        lead_id=uuid.uuid4(), url=SECRET_URL, attempt=number, success=success,
        status_code=200 if success else 500, error=None if success else "HTTP 500",
    )


class FakeSession:
    """Just enough of a SQLAlchemy session for the dashboard routes."""

    def __init__(self, leads: list[Lead] = (), events: list[LeadEvent] = (), deliveries: list[WebhookDelivery] = ()):  # type: ignore[assignment]
        self.leads = list(leads)
        self.events = list(events)
        self.deliveries = list(deliveries)

    def __enter__(self) -> "FakeSession":
        return self

    def __exit__(self, *args: Any) -> None:
        pass

    def get(self, model: type, key: Any) -> Any:
        if model is Lead:
            return next((lead for lead in self.leads if lead.id == key), None)
        return None  # e.g. Setting: no webhook URL configured

    def scalars(self, query: Any) -> list[Any]:
        entity = query.column_descriptions[0]["entity"]
        return {Lead: self.leads, LeadEvent: self.events, WebhookDelivery: self.deliveries}[entity]


@pytest.fixture
def fake_db(monkeypatch: pytest.MonkeyPatch) -> FakeSession:
    session = FakeSession()
    monkeypatch.setattr(web, "_session", lambda: session)
    return session


def render_detail(lead: Lead, deliveries: list[WebhookDelivery] = (), **extra: Any) -> str:  # type: ignore[assignment]
    template = web.templates.get_template("partials/lead_detail.html")
    return template.render(web.detail_context(lead, [], list(deliveries), **extra))


def tags_with(attribute: str, html: str) -> list[str]:
    return re.findall(rf"<[^>]*{attribute}[^>]*>", html, flags=re.DOTALL)


# --- The page -----------------------------------------------------------------------------------


def test_home_page_has_form_presets_and_loaders_without_db(monkeypatch: pytest.MonkeyPatch) -> None:
    def no_db() -> None:
        raise AssertionError("the home page must not touch the database")

    monkeypatch.setattr(web, "_session", no_db)
    html = client.get("/").text
    assert "Process lead" in html
    for preset in web.PRESETS:
        assert preset["label"] in html
    assert 'hx-get="/ui/leads?status=ALL"' in html
    assert 'hx-get="/ui/settings/webhook"' in html


def test_every_action_button_disables_itself_while_running(fake_db: FakeSession) -> None:
    pages = [
        client.get("/").text,  # intake Submit + CSV Upload
        render_detail(make_lead("NEEDS_REVIEW")),  # Approve + Reject
        render_detail(make_lead("AUTO_QUALIFIED"), [delivery(1, False)]),  # Retry
        client.get("/ui/settings/webhook").text,  # Save
    ]
    action_tags = [tag for page in pages for tag in tags_with("hx-post", page)]
    assert len(action_tags) == 6
    assert all('hx-disabled-elt="this"' in tag for tag in action_tags)


# --- Bulk CSV ----------------------------------------------------------------------------------------


def progress(finished: bool) -> Any:
    from triage.models import Batch, BatchRow
    from triage.pipeline.batch import BatchProgress

    batch = Batch(id=uuid.uuid4(), filename="leads.csv", total_rows=2, status="DONE" if finished else "PROCESSING")
    rows = [
        BatchRow(row_number=2, status="DONE", lead_id=uuid.uuid4()),
        BatchRow(row_number=3, status="DONE" if finished else "PENDING", error=None),
    ]
    return BatchProgress(batch, rows, {"DONE": 2 if finished else 1, "PENDING": 0 if finished else 1})


def test_progress_polls_while_unfinished_and_stops_when_done() -> None:
    template = web.templates.get_template("partials/batch_progress.html")
    running = template.render(progress=progress(False))
    done = template.render(progress=progress(True))
    assert 'hx-trigger="load delay:2s"' in running and "/tick" in running
    assert "hx-trigger" not in done.split("<table>")[0]  # no more polling
    assert "1 / 2 rows finished" in running and "2 / 2 rows finished" in done


def test_rejected_csv_shows_error_under_the_upload_form(fake_db: FakeSession) -> None:
    response = client.post("/ui/batches", files={"file": ("leads.csv", b"name,email\nbob,b@x.io\n", "text/csv")})
    assert response.headers["hx-retarget"] == "#batch-message"
    assert "File rejected: missing required column(s)" in response.text


def test_api_upload_rejects_bad_csv_with_400(fake_db: FakeSession) -> None:
    response = client.post("/api/batches", files={"file": ("leads.csv", b'source,raw_text\nemail,"open\n', "text/csv")})
    assert response.status_code == 400
    assert "malformed CSV" in response.json()["error"]


def test_home_page_has_the_upload_card() -> None:
    html = client.get("/").text
    assert 'hx-post="/ui/batches"' in html and 'hx-encoding="multipart/form-data"' in html


# --- Intake form ---------------------------------------------------------------------------------------


def test_empty_intake_shows_error_under_the_form(fake_db: FakeSession, monkeypatch: pytest.MonkeyPatch) -> None:
    called: list[Any] = []
    monkeypatch.setattr(web, "process_lead", lambda *args: called.append(args))
    response = client.post("/ui/leads", data={"raw_text": "   ", "source": "email"})
    assert response.headers["hx-retarget"] == "#intake-message"
    assert "raw_text must not be empty" in response.text
    assert called == []


def test_intake_shows_detail_and_refreshes_table(fake_db: FakeSession, monkeypatch: pytest.MonkeyPatch) -> None:
    lead = make_lead("NEEDS_REVIEW", raw_text="hey do u guys build ai agents")
    fake_db.leads.append(lead)
    monkeypatch.setattr(web, "process_lead", lambda source, text: ProcessOutcome(lead, "created"))
    response = client.post("/ui/leads", data={"raw_text": "hey do u guys build ai agents", "source": "form"})
    assert response.headers["hx-trigger"] == "leads-changed"
    assert "New lead processed." in response.text
    assert "hey do u guys build ai agents" in response.text


# --- Table -------------------------------------------------------------------------------------------------


def test_table_shows_tabs_and_marks_the_active_one(fake_db: FakeSession) -> None:
    fake_db.leads.append(make_lead("NEEDS_REVIEW"))
    html = client.get("/ui/leads?status=NEEDS_REVIEW").text
    for _, label in web.STATUS_TABS:
        assert label in html
    assert re.search(r'aria-pressed="true"\s+hx-get="/ui/leads\?status=NEEDS_REVIEW"', html)
    assert "Needs Review" in html and "doc.rahul99@gmail.com" in html


def test_unknown_filter_falls_back_to_all(fake_db: FakeSession) -> None:
    html = client.get("/ui/leads?status=HACKED").text
    assert re.search(r'aria-pressed="true"\s+hx-get="/ui/leads\?status=ALL"', html)


# --- Detail panel -------------------------------------------------------------------------------------------


def test_lead_text_is_escaped_not_executed() -> None:
    html = render_detail(make_lead(raw_text="<script>alert('hi')</script>"))
    assert "&lt;script&gt;" in html
    assert "<script>alert" not in html


def test_review_form_only_for_needs_review() -> None:
    assert "/approve" in render_detail(make_lead("NEEDS_REVIEW"))
    assert "/reject" in render_detail(make_lead("NEEDS_REVIEW"))
    assert "/approve" not in render_detail(make_lead("AUTO_QUALIFIED"))


def test_retry_button_only_when_last_attempt_failed() -> None:
    auto = make_lead("AUTO_QUALIFIED")
    assert "Retry webhook" in render_detail(auto, [delivery(1, False)])
    assert "retry-webhook" not in render_detail(auto, [delivery(1, False), delivery(2, True)])
    assert "Send webhook" in render_detail(auto, [])  # never sent
    assert "retry-webhook" not in render_detail(make_lead("REJECTED"), [delivery(1, False)])


def test_webhook_url_is_always_masked() -> None:
    html = render_detail(make_lead("AUTO_QUALIFIED"), [delivery(1, False)])
    assert "SECRET-TOKEN" not in html
    assert "https://discord.com/…" in html


def test_retry_after_success_says_already_delivered(fake_db: FakeSession, monkeypatch: pytest.MonkeyPatch) -> None:
    lead = make_lead("AUTO_QUALIFIED")
    fake_db.leads.append(lead)
    monkeypatch.setattr(web, "deliver_lead", lambda session, lead_id, trigger: DeliveryOutcome("already_delivered"))
    html = client.post(f"/ui/leads/{lead.id}/retry-webhook").text
    assert "Already delivered: nothing was sent again." in html


def test_invalid_review_edit_is_shown(fake_db: FakeSession, monkeypatch: pytest.MonkeyPatch) -> None:
    lead = make_lead("NEEDS_REVIEW")
    fake_db.leads.append(lead)

    def refuse(session: Any, lead_id: uuid.UUID, form: dict[str, str]) -> None:
        raise ReviewError("'nope' is not a valid email address")

    monkeypatch.setattr(web, "approve_lead", refuse)
    html = client.post(f"/ui/leads/{lead.id}/approve", data={"email": "nope"}).text
    assert "Not approved: &#39;nope&#39; is not a valid email address" in html


def test_missing_lead_is_404(fake_db: FakeSession) -> None:
    response = client.get(f"/ui/leads/{uuid.uuid4()}")
    assert response.status_code == 404 and "Lead not found." in response.text


# --- Settings -----------------------------------------------------------------------------------------------


def test_unsafe_webhook_url_is_not_saved(fake_db: FakeSession, monkeypatch: pytest.MonkeyPatch) -> None:
    saved: list[Any] = []
    monkeypatch.setattr(web, "save_webhook_url", lambda session, url: saved.append(url))
    html = client.post("/ui/settings/webhook", data={"url": "http://127.0.0.1:8000/admin"}).text
    assert "Not saved:" in html
    assert saved == []


def test_settings_show_masked_current_value(fake_db: FakeSession, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(web, "get_webhook_url", lambda session: SECRET_URL)
    html = client.get("/ui/settings/webhook").text
    assert "https://discord.com/…" in html and "SECRET-TOKEN" not in html
