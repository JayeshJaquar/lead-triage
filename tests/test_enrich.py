"""Tests for the enrichment step. No network: DNS, MX and websites are faked."""

import asyncio
import socket
import uuid
from collections.abc import Callable
from typing import Any

import dns.exception
import dns.resolver
import httpx
import pytest

from triage import security
from triage.models import LeadEvent
from triage.pipeline import enrich as enrich_module
from triage.pipeline.enrich import (
    CACHE_SECONDS,
    check_mx,
    check_website,
    clear_cache,
    enrich,
    save_enrichment_event,
)
from triage.schemas import Enrichment

PUBLIC_IP = "93.184.215.14"


@pytest.fixture(autouse=True)
def fresh_cache_and_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    clear_cache()

    async def lookup(host: str, port: int) -> list[str]:
        if host in {"acme.io", "www.acme.io", "app.acme.io", "northstar.ai", "domain-seller.com"}:
            return [PUBLIC_IP]
        raise socket.gaierror("name not known")

    monkeypatch.setattr(security, "_lookup", lookup)


class FakeMx:
    """Stands in for the real DNS MX lookup and counts calls."""

    def __init__(self, result: Any = None) -> None:
        self.result = result if result is not None else [(10, "mx1.acme.io")]
        self.calls = 0

    async def __call__(self, domain: str) -> list[tuple[int, str]]:
        self.calls += 1
        if isinstance(self.result, BaseException):
            raise self.result
        return self.result


def use_mx(monkeypatch: pytest.MonkeyPatch, fake: FakeMx) -> FakeMx:
    monkeypatch.setattr(enrich_module, "lookup_mx", fake)
    return fake


class FakeSite:
    """Fake website server that counts requests."""

    def __init__(self, handler: Callable[[httpx.Request], httpx.Response]) -> None:
        self.handler = handler
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return self.handler(request)

    def client(self) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=httpx.MockTransport(self))


def page(title: str = "Acme &amp; Co") -> FakeSite:
    return FakeSite(lambda r: httpx.Response(200, html=f"<html><title>\n {title} \n</title></html>"))


async def run_enrich(email: str | None, domain: str | None, site: FakeSite, **kwargs: Any) -> Any:
    async with site.client() as client:
        return await enrich(email, domain, client=client, **kwargs)


# --- check_mx ---------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("result", "valid", "error"),
    [
        ([(20, "mx2.acme.io"), (10, "mx1.acme.io")], True, None),
        (dns.resolver.NXDOMAIN(), False, "mx: domain does not exist"),
        (dns.resolver.NoAnswer(), False, "mx: no MX records"),
        (dns.exception.Timeout(), False, "mx: lookup timed out"),
        ([(0, ".")], False, "mx: domain accepts no email (null MX)"),
    ],
)
def test_check_mx(monkeypatch: pytest.MonkeyPatch, result: Any, valid: bool, error: str | None) -> None:
    use_mx(monkeypatch, FakeMx(result))
    check = asyncio.run(check_mx("acme.io"))
    assert check.domain_valid is valid
    assert check.error == error


def test_mx_hosts_sorted_by_priority(monkeypatch: pytest.MonkeyPatch) -> None:
    use_mx(monkeypatch, FakeMx([(20, "mx2.acme.io"), (10, "mx1.acme.io")]))
    assert asyncio.run(check_mx("acme.io")).mx_hosts == ["mx1.acme.io", "mx2.acme.io"]


# --- check_website --------------------------------------------------------------------------------


async def run_website(site: FakeSite) -> Any:
    async with site.client() as client:
        return await check_website("acme.io", client)


def test_title_is_extracted_and_unescaped() -> None:
    check = asyncio.run(run_website(page()))
    assert check.website_live and check.status_code == 200
    assert check.title == "Acme & Co"
    assert check.scheme == "https"


def test_https_connect_error_falls_back_to_http() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.scheme == "https":
            raise httpx.ConnectError("TLS handshake failed")
        return httpx.Response(200, html="<title>Plain</title>")

    check = asyncio.run(run_website(FakeSite(handler)))
    assert check.scheme == "http" and check.title == "Plain"


def test_website_timeout_is_logged_not_crashed() -> None:
    """The site never answers in time (https and http): not live, the timeout is in the error, no exception."""

    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("timed out", request=request)

    check = asyncio.run(run_website(FakeSite(handler)))
    assert not check.website_live and check.status_code is None
    assert check.error == "website: https failed (ReadTimeout); http failed (ReadTimeout)"


def test_slow_website_is_cut_off_by_our_own_time_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Even if the HTTP client never times out by itself, our asyncio.timeout stops a slow site."""
    monkeypatch.setattr(enrich_module, "WEBSITE_TIMEOUT_SECONDS", 0.05)

    async def slow(request: httpx.Request) -> httpx.Response:
        await asyncio.sleep(5)
        return httpx.Response(200)

    async def run() -> Any:
        async with httpx.AsyncClient(transport=httpx.MockTransport(slow)) as client:
            return await check_website("acme.io", client)

    check = asyncio.run(run())
    assert not check.website_live
    assert check.error == "website: https failed (TimeoutError); http failed (TimeoutError)"
    assert check.ms < 2000  # gave up quickly instead of waiting 5 s twice


def test_https_404_means_live_without_http_fallback() -> None:
    site = FakeSite(lambda r: httpx.Response(404, html="not found"))
    check = asyncio.run(run_website(site))
    assert check.website_live and check.status_code == 404
    assert len(site.requests) == 1  # no http retry


def test_server_error_is_not_live() -> None:
    check = asyncio.run(run_website(FakeSite(lambda r: httpx.Response(503))))
    assert not check.website_live
    assert check.error == "website: HTTP 503"


def test_redirect_to_another_domain_is_not_live() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers["host"] == "acme.io":
            return httpx.Response(302, headers={"location": "https://domain-seller.com/buy?d=acme.io"})
        return httpx.Response(403, html="<title>Just a moment...</title>")

    check = asyncio.run(run_website(FakeSite(handler)))
    assert not check.website_live
    assert check.error == "website: redirects to another domain (domain-seller.com), possibly parked"
    assert check.status_code == 403  # still recorded honestly for the trace


@pytest.mark.parametrize("target", ["https://www.acme.io/", "https://app.acme.io/login"])
def test_redirect_within_same_site_is_live(target: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.headers["host"] == "acme.io":
            return httpx.Response(301, headers={"location": target})
        return httpx.Response(200, html="<title>Acme</title>")

    check = asyncio.run(run_website(FakeSite(handler)))
    assert check.website_live and check.error is None


@pytest.mark.parametrize(
    ("final_host", "domain", "same"),
    [
        ("www.acme.io", "acme.io", True),
        ("acme.io", "www.acme.io", True),
        ("app.acme.io", "acme.io", True),
        ("hugedomains.com", "acme.io", False),
        ("notacme.io", "acme.io", False),  # ends with "acme.io" but is a different site
    ],
)
def test_is_same_site(final_host: str, domain: str, same: bool) -> None:
    assert enrich_module.is_same_site(final_host, domain) is same


def test_unresolvable_domain_is_reported() -> None:
    async def run() -> Any:
        async with page().client() as client:
            return await check_website("does-not-exist.example", client)

    check = asyncio.run(run())
    assert not check.website_live
    assert "could not resolve" in (check.error or "")


# --- enrich ------------------------------------------------------------------------------------------


def test_free_email_is_flagged(monkeypatch: pytest.MonkeyPatch) -> None:
    use_mx(monkeypatch, FakeMx([(5, "gmail-smtp-in.l.google.com")]))
    result = asyncio.run(run_enrich("doc.rahul99@gmail.com", None, page()))
    assert result.enrichment.is_free_email is True
    assert result.enrichment.website_live is None  # no domain -> not checked


def test_no_email_means_mx_not_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = use_mx(monkeypatch, FakeMx())
    result = asyncio.run(run_enrich(None, "acme.io", page()))
    assert result.enrichment.domain_valid is None
    assert result.enrichment.is_free_email is None
    assert fake.calls == 0


def test_unexpected_error_becomes_an_error_line(monkeypatch: pytest.MonkeyPatch) -> None:
    use_mx(monkeypatch, FakeMx(RuntimeError("bug!")))
    result = asyncio.run(run_enrich("neha@acme.io", "acme.io", page()))
    assert result.enrichment.domain_valid is False
    assert "mx: unexpected error (RuntimeError)" in result.enrichment.enrichment_errors
    assert result.enrichment.website_live is True  # the other check still finished


def test_checks_run_at_the_same_time(monkeypatch: pytest.MonkeyPatch) -> None:
    async def run() -> Any:
        website_started = asyncio.Event()

        async def mx_waiting_for_website(domain: str) -> list[tuple[int, str]]:
            # If the checks ran one after another, this would wait forever (-> timeout).
            await asyncio.wait_for(website_started.wait(), timeout=1)
            return [(10, "mx1.acme.io")]

        async def site(request: httpx.Request) -> httpx.Response:
            website_started.set()
            return httpx.Response(200, html="<title>ok</title>")

        monkeypatch.setattr(enrich_module, "lookup_mx", mx_waiting_for_website)
        async with httpx.AsyncClient(transport=httpx.MockTransport(site)) as client:
            return await enrich("neha@acme.io", "acme.io", client=client)

    result = asyncio.run(run())
    assert result.enrichment.domain_valid is True
    assert result.enrichment.website_live is True


# --- to_api ---------------------------------------------------------------------------------------


def test_to_api_turns_not_checked_into_false_with_notes() -> None:
    stored = Enrichment()  # nothing checked
    api = stored.to_api()
    assert (api["domain_valid"], api["is_free_email"], api["website_live"]) == (False, False, False)
    assert api["enrichment_errors"] == ["mx: skipped (no email)", "website: skipped (no domain)"]
    assert stored.domain_valid is None  # stored value unchanged


def test_to_api_keeps_real_false_without_skip_note() -> None:
    api = Enrichment(domain_valid=False, website_live=False, enrichment_errors=["mx: no MX records"]).to_api()
    assert api["domain_valid"] is False
    assert api["enrichment_errors"] == ["mx: no MX records"]


# --- cache ------------------------------------------------------------------------------------------


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def test_repeated_domain_uses_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = use_mx(monkeypatch, FakeMx())
    site = page()
    clock = FakeClock()
    first = asyncio.run(run_enrich("a@acme.io", "acme.io", site, clock=clock))
    second = asyncio.run(run_enrich("b@acme.io", "acme.io", site, clock=clock))
    assert fake.calls == 1 and len(site.requests) == 1  # looked up only once
    assert first.details["mx"]["cache_hit"] is False
    assert second.details["mx"]["cache_hit"] is True
    assert second.details["website"]["cache_hit"] is True
    assert second.enrichment == first.enrichment


def test_cache_expires_after_ten_minutes(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = use_mx(monkeypatch, FakeMx())
    site = page()
    clock = FakeClock()
    asyncio.run(run_enrich("a@acme.io", "acme.io", site, clock=clock))
    clock.now += CACHE_SECONDS + 1
    asyncio.run(run_enrich("a@acme.io", "acme.io", site, clock=clock))
    assert fake.calls == 2 and len(site.requests) == 2


# --- saving the trace --------------------------------------------------------------------------------


class FakeSession:
    def __init__(self) -> None:
        self.added: list[Any] = []
        self.committed = False

    def add(self, obj: Any) -> None:
        self.added.append(obj)

    def commit(self) -> None:
        self.committed = True


def test_save_enrichment_event(monkeypatch: pytest.MonkeyPatch) -> None:
    use_mx(monkeypatch, FakeMx())
    result = asyncio.run(run_enrich("neha@acme.io", "acme.io", page()))
    session = FakeSession()
    lead_id = uuid.uuid4()
    save_enrichment_event(session, lead_id, result)  # type: ignore[arg-type]
    (event,) = session.added
    assert isinstance(event, LeadEvent) and event.step == "enrich" and event.lead_id == lead_id
    assert event.payload["enrichment"]["website_title"] == "Acme & Co"
    assert event.payload["details"]["mx"]["mx_hosts"] == ["mx1.acme.io"]
    assert session.committed
