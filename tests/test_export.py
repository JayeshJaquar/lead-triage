"""Tests for GET /api/leads/export. The database is a tiny fake."""

import csv
import io
import uuid
from datetime import UTC, datetime
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.dialects import postgresql

from main import app
from triage import web
from triage.models import Lead

client = TestClient(app)


def lead(i: int = 0, raw_text: str = "hello", status: str = "NEEDS_REVIEW") -> Lead:
    return Lead(
        id=uuid.uuid4(), source="email", raw_text=raw_text, content_hash=str(i), status=status,
        created_at=datetime(2026, 12, 1, 12, 0, tzinfo=UTC), external_id=None,
        extracted={"contact_name": f"Person {i}", "email": "p@acme.io", "intent": "SALES", "confidence_score": 0.9,
                   "missing_fields": ["budget"]},
        enrichment={"domain_valid": True, "website_live": None, "enrichment_errors": []},
        routing_reason="r",
    )


class FakeSession:
    def __init__(self, leads: list[Lead]) -> None:
        self.leads = leads
        self.queries: list[Any] = []

    def __enter__(self) -> "FakeSession":
        return self

    def __exit__(self, *args: Any) -> None:
        pass

    def scalars(self, query: Any) -> list[Lead]:
        self.queries.append(query)
        return self.leads


def use_leads(monkeypatch: pytest.MonkeyPatch, leads: list[Lead]) -> FakeSession:
    session = FakeSession(leads)
    monkeypatch.setattr(web, "_session", lambda: session)
    return session


def read_csv(response: Any) -> list[list[str]]:
    text = response.content.decode("utf-8")
    assert text.startswith("﻿")  # BOM so Excel reads UTF-8
    return list(csv.reader(io.StringIO(text[1:], newline="")))


def test_header_and_attachment(monkeypatch: pytest.MonkeyPatch) -> None:
    use_leads(monkeypatch, [lead()])
    response = client.get("/api/leads/export?status=NEEDS_REVIEW")
    assert response.headers["content-type"].startswith("text/csv")
    assert response.headers["content-disposition"].startswith('attachment; filename="leads-needs_review-')
    header, row = read_csv(response)
    assert header == web.EXPORT_COLUMNS
    assert row[web.EXPORT_COLUMNS.index("contact_name")] == "Person 0"
    assert row[web.EXPORT_COLUMNS.index("domain_valid")] == "true"
    assert row[web.EXPORT_COLUMNS.index("website_live")] == ""  # None = not checked
    assert row[web.EXPORT_COLUMNS.index("missing_fields")] == '["budget"]'


def test_exports_everything_not_just_the_first_100(monkeypatch: pytest.MonkeyPatch) -> None:
    session = use_leads(monkeypatch, [lead(i) for i in range(150)])
    rows = read_csv(client.get("/api/leads/export"))
    assert len(rows) == 151  # header + 150
    assert session.queries[0]._limit_clause is None  # the table's .limit(100) is NOT applied


def test_multiline_text_survives(monkeypatch: pytest.MonkeyPatch) -> None:
    use_leads(monkeypatch, [lead(raw_text='line one\nline "two", with comma')])
    _, row = read_csv(client.get("/api/leads/export"))
    assert row[-1] == 'line one\nline "two", with comma'


@pytest.mark.parametrize("dangerous", ["=HYPERLINK(\"http://evil\")", "+1+1", "-2+3", "@SUM(A1)", "\tTAB"])
def test_formula_injection_is_neutralised(monkeypatch: pytest.MonkeyPatch, dangerous: str) -> None:
    use_leads(monkeypatch, [lead(raw_text=dangerous)])
    _, row = read_csv(client.get("/api/leads/export"))
    assert row[-1] == "'" + dangerous


def test_filter_is_applied_and_unknown_status_means_all(monkeypatch: pytest.MonkeyPatch) -> None:
    session = use_leads(monkeypatch, [])
    client.get("/api/leads/export?status=APPROVED")
    client.get("/api/leads/export?status=DROP TABLE")
    approved, everything = (str(q.compile(dialect=postgresql.dialect())) for q in session.queries)
    assert "leads.status =" in approved
    assert "leads.status =" not in everything


def test_safe_cell_values() -> None:
    assert web.safe_cell(None) == ""
    assert web.safe_cell(False) == "false"
    assert web.safe_cell(["a", "b"]) == '["a", "b"]'
    assert web.safe_cell("plain text") == "plain text"
