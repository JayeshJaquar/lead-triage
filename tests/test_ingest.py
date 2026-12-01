"""Tests for POST /api/ingest. The pipeline is faked, so no database or LLM is used."""

import uuid
from typing import Any

import pytest
from fastapi.testclient import TestClient

import main
from main import app
from triage.models import Lead, LeadStatus
from triage.pipeline.process import LeadNotSaved, ProcessOutcome

client = TestClient(app)

SPEC_TOP_KEYS = ["lead_id", "status", "extracted", "enrichment", "routing_reason"]
SPEC_EXTRACTED_KEYS = [
    "contact_name", "email", "company_name", "company_domain", "intent", "urgency",
    "budget", "summary", "confidence_score", "missing_fields",
]
SPEC_ENRICHMENT_KEYS = [
    "domain_valid", "is_free_email", "website_live", "website_status_code",
    "website_title", "enrichment_errors",
]


def finished_lead() -> Lead:
    return Lead(
        id=uuid.uuid4(),
        source="email",
        raw_text="Hi, I'm Rohan from Acme Logistics (rohan@acmelogistics.io).",
        content_hash="x" * 64,
        status=LeadStatus.AUTO_QUALIFIED,
        extracted={
            "contact_name": "Rohan", "email": "rohan@acmelogistics.io", "company_name": "Acme Logistics",
            "company_domain": "acmelogistics.io", "intent": "SALES", "urgency": "HIGH", "budget": "$8k",
            "summary": "Wants invoice automation.", "confidence_score": 0.92, "missing_fields": [],
        },
        # Stored form: None = "not checked" (website here).
        enrichment={
            "domain_valid": True, "is_free_email": False, "website_live": None,
            "website_status_code": None, "website_title": None, "enrichment_errors": [],
        },
        routing_reason="intent SALES; confidence 0.92 >= 0.75",
    )


@pytest.fixture
def fake_pipeline(monkeypatch: pytest.MonkeyPatch) -> dict[str, Any]:
    """Replace process_lead. Tests choose what it returns via state['kind'] / state['error']."""
    state: dict[str, Any] = {"kind": "created", "error": None, "calls": []}

    def fake_process_lead(source: str, raw_text: str, external_id: str | None = None) -> ProcessOutcome:
        state["calls"].append((source, raw_text, external_id))
        if state["error"]:
            raise state["error"]
        return ProcessOutcome(finished_lead(), state["kind"])

    monkeypatch.setattr(main, "process_lead", fake_process_lead)
    return state


# --- 400 errors ---------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "message"),
    [
        ({}, "raw_text is required"),
        ({"raw_text": None}, "raw_text is required"),
        ({"raw_text": 42}, "raw_text must be a string"),
        ({"raw_text": ["a"]}, "raw_text must be a string"),
        ({"raw_text": ""}, "raw_text must not be empty"),
        ({"raw_text": "   \n "}, "raw_text must not be empty"),
        ({"raw_text": "x" * 20_001}, "raw_text is too long (max 20000 characters)"),
        ({"raw_text": "hi", "source": "fax"}, "source must be one of: dm, email, form, transcript"),
        ({"raw_text": "hi", "source": 5}, "source must be one of: dm, email, form, transcript"),
        ({"raw_text": "hi", "external_id": 7}, "external_id must be a string of at most 255 characters"),
        ({"raw_text": "hi", "external_id": "e" * 256}, "external_id must be a string of at most 255 characters"),
        (["raw_text", "hi"], "request body must be a JSON object"),
    ],
)
def test_bad_bodies_get_400(fake_pipeline: dict[str, Any], body: Any, message: str) -> None:
    response = client.post("/api/ingest", json=body)
    assert response.status_code == 400
    assert response.json() == {"error": message}
    assert fake_pipeline["calls"] == []  # nothing was processed


@pytest.mark.parametrize("raw", [b"", b"{not json", b"\xff\xfe"])
def test_invalid_json_gets_400(fake_pipeline: dict[str, Any], raw: bytes) -> None:
    response = client.post("/api/ingest", content=raw, headers={"content-type": "application/json"})
    assert response.status_code == 400
    assert response.json() == {"error": "request body must be valid JSON"}


# --- Success responses ------------------------------------------------------------------------------


def test_new_lead_returns_201_with_exact_spec_shape(fake_pipeline: dict[str, Any]) -> None:
    response = client.post("/api/ingest", json={"source": "email", "raw_text": "Hi from Rohan"})
    assert response.status_code == 201
    assert "x-duplicate" not in response.headers
    data = response.json()
    assert list(data) == SPEC_TOP_KEYS
    assert list(data["extracted"]) == SPEC_EXTRACTED_KEYS
    assert list(data["enrichment"]) == SPEC_ENRICHMENT_KEYS
    # Stored None becomes a real boolean in the API, with the reason noted.
    assert data["enrichment"]["website_live"] is False
    assert "website: skipped (no domain)" in data["enrichment"]["enrichment_errors"]
    assert isinstance(data["lead_id"], str)


def test_missing_source_is_stored_as_unknown(fake_pipeline: dict[str, Any]) -> None:
    client.post("/api/ingest", json={"raw_text": "hello"})
    assert fake_pipeline["calls"] == [("unknown", "hello", None)]


def test_source_is_normalized(fake_pipeline: dict[str, Any]) -> None:
    client.post("/api/ingest", json={"raw_text": "hello", "source": " Email ", "external_id": "A-1"})
    assert fake_pipeline["calls"] == [("email", "hello", "A-1")]


def test_finished_duplicate_returns_200_with_header(fake_pipeline: dict[str, Any]) -> None:
    fake_pipeline["kind"] = "duplicate"
    response = client.post("/api/ingest", json={"raw_text": "Hi from Rohan"})
    assert response.status_code == 200
    assert response.headers["x-duplicate"] == "true"
    data = response.json()
    assert list(data) == SPEC_TOP_KEYS + ["duplicate"]  # spec shape + the flag
    assert data["duplicate"] is True


def test_duplicate_still_processing_returns_202(fake_pipeline: dict[str, Any]) -> None:
    fake_pipeline["kind"] = "processing"
    response = client.post("/api/ingest", json={"raw_text": "Hi from Rohan"})
    assert response.status_code == 202
    assert response.headers["x-duplicate"] == "true"
    data = response.json()
    assert data["status"] == "PROCESSING"
    assert data["message"] == "identical lead is already being processed"
    assert set(data) == {"lead_id", "status", "message"}


def test_database_down_returns_503(fake_pipeline: dict[str, Any]) -> None:
    fake_pipeline["error"] = LeadNotSaved("database unavailable")
    response = client.post("/api/ingest", json={"raw_text": "hello"})
    assert response.status_code == 503
    assert response.json() == {"error": "database unavailable; lead was not saved, please retry"}


def test_unexpected_error_returns_json_500(fake_pipeline: dict[str, Any]) -> None:
    fake_pipeline["error"] = RuntimeError("boom")
    response = client.post("/api/ingest", json={"raw_text": "hello"})
    assert response.status_code == 500
    assert response.json() == {"error": "internal error"}
