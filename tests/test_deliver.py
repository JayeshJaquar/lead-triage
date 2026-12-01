"""Tests for the outbound webhook. No real network: DNS and the webhook server are faked.

Tests marked `needs_db` use the real database (row locks!) and only run with RUN_DB_TESTS=1.
"""

import asyncio
import json
import os
import socket
import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from sqlalchemy import delete, inspect, select
from sqlalchemy.orm import Session

from triage import security
from triage.models import Lead, LeadEvent, LeadStatus, WebhookDelivery
from triage.pipeline import deliver
from triage.pipeline.deliver import (
    DISCORD_MAX_CHARS,
    InvalidWebhookURL,
    _send,
    build_payload,
    deliver_lead,
    mask_url,
    needs_retry,
    validate_webhook_url,
    webhook_kind,
)

PUBLIC_IP = "93.184.215.14"
HOOK = "https://webhook.site/test-token"

LEAD_JSON: dict[str, Any] = {
    "lead_id": "1f129393-3ccd-49ad-8c7e-9937e6e8b3f5",
    "status": "AUTO_QUALIFIED",
    "extracted": {
        "contact_name": "Aarav", "email": "aarav@northstar.ai", "company_name": "Northstar Robotics",
        "company_domain": "northstar.ai", "intent": "SALES", "urgency": "MEDIUM", "budget": "$12k",
        "summary": "Wants a workflow integration.", "confidence_score": 1.0, "missing_fields": [],
    },
    "enrichment": {
        "domain_valid": True, "is_free_email": False, "website_live": True, "website_status_code": 200,
        "website_title": "Northstar", "enrichment_errors": [],
    },
    "routing_reason": "intent SALES; confidence 1.00 >= 0.75",
}


@pytest.fixture(autouse=True)
def fake_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    table = {
        "webhook.site": [PUBLIC_IP],
        "discord.com": [PUBLIC_IP],
        "hooks.slack.com": [PUBLIC_IP],
        "evil.example": ["10.0.0.5"],
        "localhost": ["127.0.0.1"],
    }

    async def lookup(host: str, port: int) -> list[str]:
        if host not in table:
            raise socket.gaierror("name not known")
        return table[host]

    monkeypatch.setattr(security, "_lookup", lookup)


class FakeHook:
    """A fake webhook server: replies in order (the last reply repeats) and counts requests."""

    def __init__(self, *replies: Any, delay: float = 0.0) -> None:
        self.replies = list(replies) or [httpx.Response(200, text="ok")]
        self.requests: list[httpx.Request] = []
        self.delay = delay
        self.lock = threading.Lock()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if self.delay:
            time.sleep(self.delay)
        with self.lock:
            self.requests.append(request)
            reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        return reply

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


# --- Where it goes, what we send, what we show ---------------------------------------------------


@pytest.mark.parametrize(
    ("url", "kind"),
    [
        ("https://discord.com/api/webhooks/1/abc", "discord"),
        ("https://discordapp.com/api/webhooks/1/abc", "discord"),
        ("https://discord.com/channels/1", "generic"),  # not a webhook path
        ("https://hooks.slack.com/services/T/B/x", "slack"),
        ("https://webhook.site/abc", "generic"),
    ],
)
def test_webhook_kind(url: str, kind: str) -> None:
    assert webhook_kind(url) == kind


def test_generic_payload_is_exactly_the_lead_json() -> None:
    assert build_payload(HOOK, LEAD_JSON) == LEAD_JSON


def test_discord_payload_is_a_chat_message_with_the_json() -> None:
    payload = build_payload("https://discord.com/api/webhooks/1/abc", LEAD_JSON)
    assert list(payload) == ["content"]
    assert payload["content"].startswith("New AUTO_QUALIFIED lead: Aarav, Northstar Robotics, aarav@northstar.ai")
    assert "```json" in payload["content"] and '"lead_id"' in payload["content"]


def test_long_discord_message_is_truncated_to_the_limit() -> None:
    huge = {**LEAD_JSON, "extracted": {**LEAD_JSON["extracted"], "summary": "x" * 5000}}
    content = build_payload("https://discord.com/api/webhooks/1/abc", huge)["content"]
    assert len(content) <= DISCORD_MAX_CHARS
    assert content.endswith("… (truncated)\n```")


def test_slack_payload_uses_text() -> None:
    payload = build_payload("https://hooks.slack.com/services/T/B/x", LEAD_JSON)
    assert list(payload) == ["text"] and "Aarav" in payload["text"]


def test_mask_url_hides_the_secret_token() -> None:
    assert mask_url("https://discord.com/api/webhooks/123/SECRET-TOKEN") == "https://discord.com/…"
    assert mask_url(None) == "not set"


# --- Validating the URL when it is saved -----------------------------------------------------------


@pytest.mark.parametrize(
    "url",
    [
        "ftp://webhook.site/x",
        "http://localhost/x",
        "http://10.0.0.5/x",
        "http://169.254.169.254/latest/meta-data",
        "https://webhook.site:6379/x",
        "https://user:pw@webhook.site/x",
        "http://evil.example/x",  # public-looking name, private address
        "https://no-such-host.invalid/x",
        "not a url",
    ],
)
def test_unsafe_or_bad_urls_are_refused(url: str) -> None:
    with pytest.raises(InvalidWebhookURL):
        asyncio.run(validate_webhook_url(url))


def test_good_url_is_accepted() -> None:
    assert asyncio.run(validate_webhook_url("  https://webhook.site/abc  ")) == "https://webhook.site/abc"


# --- Sending one request -------------------------------------------------------------------------------


def test_send_success_is_pinned_and_posts_json() -> None:
    hook = FakeHook(httpx.Response(200, text="thanks"))
    status, snippet, error = asyncio.run(_send(HOOK, LEAD_JSON, hook.transport))
    assert (status, snippet, error) == (200, "thanks", None)
    request = hook.requests[0]
    assert request.method == "POST"
    assert request.url.host == PUBLIC_IP  # connected to the checked address
    assert request.headers["host"] == "webhook.site"
    assert json.loads(request.content) == LEAD_JSON


def test_send_does_not_follow_redirects() -> None:
    hook = FakeHook(httpx.Response(302, headers={"location": "http://evil.example/"}))
    status, _, error = asyncio.run(_send(HOOK, LEAD_JSON, hook.transport))
    assert status == 302 and error is None
    assert len(hook.requests) == 1  # the redirect was NOT followed


def test_send_to_private_address_is_blocked() -> None:
    hook = FakeHook()
    status, _, error = asyncio.run(_send("http://evil.example/hook", LEAD_JSON, hook.transport))
    assert status is None and error is not None and error.startswith("blocked")
    assert hook.requests == []  # nothing was sent


def test_send_timeout_is_reported() -> None:
    hook = FakeHook(httpx.ReadTimeout("slow"))
    status, _, error = asyncio.run(_send(HOOK, LEAD_JSON, hook.transport))
    assert status is None and error == "timed out after 5s"


# --- needs_retry --------------------------------------------------------------------------------------------


def attempt(number: int, success: bool) -> WebhookDelivery:
    return WebhookDelivery(lead_id=uuid.uuid4(), url=HOOK, attempt=number, success=success)


def test_needs_retry() -> None:
    assert needs_retry("AUTO_QUALIFIED", []) is True  # never sent
    assert needs_retry("APPROVED", [attempt(1, False)]) is True
    assert needs_retry("APPROVED", [attempt(1, False), attempt(2, True)]) is False
    assert needs_retry("NEEDS_REVIEW", []) is False  # not deliverable
    assert needs_retry("REJECTED", [attempt(1, False)]) is False


# --- Real database: locking, attempt numbers, races ------------------------------------------------------------

needs_db = pytest.mark.skipif(
    os.environ.get("RUN_DB_TESTS") != "1", reason="set RUN_DB_TESTS=1 to run against the real database"
)


@pytest.fixture
def db_lead(monkeypatch: pytest.MonkeyPatch) -> Iterator[uuid.UUID]:
    """An AUTO_QUALIFIED lead in the real DB; the webhook URL is faked (real settings untouched)."""
    from triage.db import get_engine

    monkeypatch.setattr(deliver, "get_webhook_url", lambda session: HOOK)
    lead_id = uuid.uuid4()
    with Session(get_engine()) as session:
        session.add(
            Lead(
                id=lead_id, source="email", raw_text=f"pytest deliver {lead_id}", content_hash=uuid.uuid4().hex,
                status=LeadStatus.AUTO_QUALIFIED, extracted=LEAD_JSON["extracted"],
                enrichment=LEAD_JSON["enrichment"], routing_reason="test",
            )
        )
        session.commit()
    yield lead_id
    with Session(get_engine()) as session:
        session.execute(delete(Lead).where(Lead.id == lead_id))  # CASCADE removes deliveries + events
        session.commit()


def run_deliver(lead_id: uuid.UUID, trigger: str, hook: FakeHook) -> str:
    from triage.db import get_engine

    with Session(get_engine(), expire_on_commit=False) as session:
        return deliver_lead(session, lead_id, trigger, transport=hook.transport).result  # type: ignore[arg-type]


def attempts_in_db(lead_id: uuid.UUID) -> list[tuple[int, bool]]:
    from triage.db import get_engine

    with Session(get_engine()) as session:
        rows = session.scalars(
            select(WebhookDelivery).where(WebhookDelivery.lead_id == lead_id).order_by(WebhookDelivery.attempt)
        )
        return [(row.attempt, row.success) for row in rows]


@needs_db
def test_retry_after_success_sends_nothing(db_lead: uuid.UUID) -> None:
    hook = FakeHook(httpx.Response(200))
    assert run_deliver(db_lead, "auto_qualified", hook) == "sent"
    assert run_deliver(db_lead, "retry", hook) == "already_delivered"
    assert len(hook.requests) == 1
    assert attempts_in_db(db_lead) == [(1, True)]


@needs_db
def test_attempt_numbers_stay_1_2_3(db_lead: uuid.UUID) -> None:
    hook = FakeHook(httpx.Response(500), httpx.Response(503), httpx.Response(200))
    assert run_deliver(db_lead, "auto_qualified", hook) == "sent"
    assert run_deliver(db_lead, "retry", hook) == "sent"
    assert run_deliver(db_lead, "retry", hook) == "sent"
    assert attempts_in_db(db_lead) == [(1, False), (2, False), (3, True)]
    assert run_deliver(db_lead, "retry", hook) == "already_delivered"  # a 4th retry sends nothing
    assert len(hook.requests) == 3


@needs_db
def test_two_racing_retries_send_once(db_lead: uuid.UUID) -> None:
    assert run_deliver(db_lead, "auto_qualified", FakeHook(httpx.Response(500))) == "sent"  # attempt 1 fails

    hook = FakeHook(httpx.Response(200), delay=0.5)  # slow server, so the two retries overlap
    barrier = threading.Barrier(2)
    results: list[str] = []
    errors: list[BaseException] = []

    def retry() -> None:
        try:
            barrier.wait()
            results.append(run_deliver(db_lead, "retry", hook))
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=retry) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert not errors
    assert sorted(results) == ["already_delivered", "sent"]  # the second waited on the lock
    assert len(hook.requests) == 1
    assert attempts_in_db(db_lead) == [(1, False), (2, True)]


@needs_db
def test_deliver_event_never_contains_the_full_url(db_lead: uuid.UUID) -> None:
    from triage.db import get_engine

    run_deliver(db_lead, "auto_qualified", FakeHook(httpx.Response(200)))
    with Session(get_engine()) as session:
        payloads = list(
            session.scalars(select(LeadEvent.payload).where(LeadEvent.lead_id == db_lead, LeadEvent.step == "deliver"))
        )
    assert payloads and all("test-token" not in json.dumps(payload) for payload in payloads)
    assert payloads[0]["host"] == "webhook.site"


@needs_db
def test_unique_attempt_index_exists_in_database() -> None:
    from triage.db import get_engine

    indexes = {index["name"]: index for index in inspect(get_engine()).get_indexes("webhook_deliveries")}
    assert indexes["uq_webhook_deliveries_lead_attempt"]["unique"]
    assert indexes["uq_webhook_deliveries_lead_attempt"]["column_names"] == ["lead_id", "attempt"]
