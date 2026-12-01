"""Pipeline step 4: send qualified leads to the outbound webhook the user configured.

- The URL lives in the `settings` table (key "outbound_webhook_url").
- AUTO_QUALIFIED and APPROVED leads are POSTed there (5 s limit).
- Every attempt is saved in webhook_deliveries, so failures are visible and retryable.
- The SSRF guard applies here too: the URL is checked when saved AND on every send.
"""

import asyncio
import json
import time
import uuid
from dataclasses import dataclass
from typing import Any, Literal

import httpx
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from triage.models import Lead, LeadEvent, LeadStatus, Setting, WebhookDelivery
from triage.pipeline.responses import build_ingest_response
from triage.security import DEFAULT_PORTS, FetchError, UnsafeURLError, check_url, resolve_public_ips, safe_post

WEBHOOK_SETTING_KEY = "outbound_webhook_url"
DELIVERY_TIMEOUT_SECONDS = 5.0
MAX_WEBHOOK_URL_CHARS = 2000
DISCORD_HOSTS = {"discord.com", "discordapp.com", "ptb.discord.com", "canary.discord.com"}
DISCORD_MAX_CHARS = 2000  # Discord rejects longer messages
SLACK_MAX_CHARS = 39_000  # Slack's limit is about 40k
DELIVERABLE_STATUSES = {LeadStatus.AUTO_QUALIFIED, LeadStatus.APPROVED}

Trigger = Literal["auto_qualified", "approved", "retry"]
Result = Literal["sent", "already_delivered", "skipped_no_url", "not_deliverable", "error"]


# --- Settings -------------------------------------------------------------------------------------


class InvalidWebhookURL(ValueError):
    """The URL can't be used as a webhook (shown to the user as-is)."""


def get_webhook_url(session: Session) -> str | None:
    setting = session.get(Setting, WEBHOOK_SETTING_KEY)
    return setting.value if setting else None


def save_webhook_url(session: Session, url: str | None) -> None:
    """Save the URL, or delete the setting when url is empty."""
    setting = session.get(Setting, WEBHOOK_SETTING_KEY)
    if not url:
        if setting is not None:
            session.delete(setting)
    elif setting is not None:
        setting.value = url
    else:
        session.add(Setting(key=WEBHOOK_SETTING_KEY, value=url))
    session.commit()


async def validate_webhook_url(url: str) -> str:
    """Return the cleaned URL, or raise InvalidWebhookURL with a readable reason."""
    url = url.strip()
    if len(url) > MAX_WEBHOOK_URL_CHARS:
        raise InvalidWebhookURL("URL is too long")
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL as exc:
        raise InvalidWebhookURL("not a valid URL") from exc
    if parsed.scheme not in DEFAULT_PORTS:
        raise InvalidWebhookURL("URL must start with http:// or https://")
    try:
        check_url(parsed)
        host = parsed.raw_host.decode("ascii")
        await resolve_public_ips(host, parsed.port or DEFAULT_PORTS[parsed.scheme])
    except UnsafeURLError as exc:
        raise InvalidWebhookURL(f"refused for safety: {exc}") from exc
    except FetchError as exc:
        raise InvalidWebhookURL(str(exc)) from exc
    return str(parsed)


def mask_url(url: str | None) -> str:
    """'https://discord.com/api/webhooks/123/SECRET' -> 'https://discord.com/…'.

    Discord/Slack webhook URLs contain a secret token, and the dashboard is public,
    so the UI and the trace only ever show this masked form.
    """
    if not url:
        return "not set"
    try:
        parsed = httpx.URL(url)
    except httpx.InvalidURL:
        return "(invalid URL)"
    return f"{parsed.scheme}://{parsed.host}/…"


# --- What we send ---------------------------------------------------------------------------------


def webhook_kind(url: str) -> Literal["discord", "slack", "generic"]:
    parsed = httpx.URL(url)
    host = parsed.host.lower()
    if host in DISCORD_HOSTS and parsed.path.startswith("/api/webhooks/"):
        return "discord"
    if host == "hooks.slack.com":
        return "slack"
    return "generic"


def build_payload(url: str, lead_json: dict[str, Any]) -> dict[str, Any]:
    """Generic URLs get the lead JSON itself; Discord/Slack get a chat message containing it."""
    kind = webhook_kind(url)
    if kind == "generic":
        return lead_json
    if kind == "discord":
        return {"content": _chat_text(lead_json, DISCORD_MAX_CHARS)}
    return {"text": _chat_text(lead_json, SLACK_MAX_CHARS)}


def _chat_text(lead_json: dict[str, Any], limit: int) -> str:
    extracted = lead_json.get("extracted") or {}
    who = ", ".join(
        str(value)
        for value in (extracted.get("contact_name"), extracted.get("company_name"), extracted.get("email"))
        if value
    ) or "unknown contact"
    headline = f"New {lead_json.get('status')} lead: {who}"
    body = json.dumps(lead_json, indent=2, ensure_ascii=False)
    text = f"{headline}\n```json\n{body}\n```"
    if len(text) <= limit:
        return text
    marker = "\n… (truncated)\n```"
    keep = limit - len(headline) - len("\n```json\n") - len(marker)
    return f"{headline}\n```json\n{body[:keep]}{marker}"


# --- Sending --------------------------------------------------------------------------------------


@dataclass
class DeliveryOutcome:
    result: Result
    delivery: WebhookDelivery | None = None


def needs_retry(status: str, deliveries: list[WebhookDelivery]) -> bool:
    """Show the Retry/Send button? Only for deliverable leads whose latest attempt didn't succeed."""
    if status not in DELIVERABLE_STATUSES:
        return False
    if not deliveries:
        return True  # never sent (e.g. no URL was configured yet)
    latest = max(deliveries, key=lambda delivery: delivery.attempt)
    return not latest.success


async def _send(
    url: str, payload: dict[str, Any], transport: httpx.AsyncBaseTransport | None = None
) -> tuple[int | None, str, str | None]:
    """POST once. Returns (status_code, response snippet, error). Never raises."""
    try:
        async with httpx.AsyncClient(
            transport=transport, timeout=DELIVERY_TIMEOUT_SECONDS, trust_env=False
        ) as client:
            async with asyncio.timeout(DELIVERY_TIMEOUT_SECONDS):
                result = await safe_post(client, url, payload)
    except UnsafeURLError as exc:
        return None, "", f"blocked: {exc}"
    except FetchError as exc:
        return None, "", str(exc)
    except (TimeoutError, httpx.TimeoutException):
        return None, "", f"timed out after {DELIVERY_TIMEOUT_SECONDS:.0f}s"
    except httpx.HTTPError as exc:
        return None, "", f"could not connect ({type(exc).__name__})"
    return result.status_code, result.body_snippet, None


def deliver_lead(
    session: Session,
    lead_id: uuid.UUID,
    trigger: Trigger,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
) -> DeliveryOutcome:
    """Send one lead to the webhook. Safe to call twice at once; never raises.

    `transport` lets tests replace the network.
    """
    try:
        return _deliver_locked(session, lead_id, trigger, transport)
    except Exception as exc:  # e.g. the database went away mid-way
        session.rollback()
        try:
            session.add(
                LeadEvent(
                    lead_id=lead_id,
                    step="deliver",
                    payload={"trigger": trigger, "error": type(exc).__name__},
                )
            )
            session.commit()
        except Exception:
            session.rollback()
        return DeliveryOutcome("error")


def _deliver_locked(
    session: Session,
    lead_id: uuid.UUID,
    trigger: Trigger,
    transport: httpx.AsyncBaseTransport | None,
) -> DeliveryOutcome:
    # 1. Lock this lead's row until we commit. A second retry/approve for the SAME lead
    #    waits here; other leads are not affected.
    #    populate_existing=True: re-read the row from the database even if this session
    #    already holds a copy (e.g. approve just changed the status with an UPDATE).
    #    Decisions under a lock must use the database's current values, never a stale copy.
    lead = session.scalar(
        select(Lead).where(Lead.id == lead_id).with_for_update().execution_options(populate_existing=True)
    )
    if lead is None or lead.status not in DELIVERABLE_STATUSES:
        session.commit()  # release the lock
        return DeliveryOutcome("not_deliverable")

    # 2. Decide, under the lock.
    deliveries = list(
        session.scalars(
            select(WebhookDelivery)
            .where(WebhookDelivery.lead_id == lead_id)
            .order_by(WebhookDelivery.attempt)
        )
    )
    if deliveries and deliveries[-1].success:
        session.commit()  # release the lock; nothing to send
        return DeliveryOutcome("already_delivered", deliveries[-1])

    url = get_webhook_url(session)
    if not url:
        session.add(
            LeadEvent(
                lead_id=lead_id,
                step="deliver",
                payload={"trigger": trigger, "skipped": "no webhook URL configured"},
            )
        )
        session.commit()
        return DeliveryOutcome("skipped_no_url")

    # 3. Send (still holding the lock, at most 5 s).
    attempt = (deliveries[-1].attempt if deliveries else 0) + 1
    payload = build_payload(url, build_ingest_response(lead))
    started = time.monotonic()
    status_code, snippet, error = asyncio.run(_send(url, payload, transport))
    duration_ms = int((time.monotonic() - started) * 1000)
    success = status_code is not None and 200 <= status_code < 300
    if error is None and not success:
        error = f"HTTP {status_code}" + (" (redirects are not followed)" if 300 <= (status_code or 0) < 400 else "")

    # 4. Record the attempt, then commit (which releases the lock).
    delivery = WebhookDelivery(
        lead_id=lead_id,
        url=url,
        attempt=attempt,
        success=success,
        status_code=status_code,
        response_snippet=snippet[:500] or None,
        error=error,
        duration_ms=duration_ms,
    )
    session.add(delivery)
    session.add(
        LeadEvent(
            lead_id=lead_id,
            step="deliver",
            payload={
                "trigger": trigger,
                "attempt": attempt,
                "host": httpx.URL(url).host,  # never the full URL: it may contain a secret token
                "success": success,
                "status_code": status_code,
                "error": error,
            },
            duration_ms=duration_ms,
        )
    )
    try:
        session.commit()
    except IntegrityError:
        # The unique (lead_id, attempt) index caught a second writer: don't record twice.
        session.rollback()
        return DeliveryOutcome("already_delivered")
    return DeliveryOutcome("sent", delivery)
