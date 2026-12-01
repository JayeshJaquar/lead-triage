"""Pipeline step 2: live checks on the lead's email domain and company website.

- MX lookup: does the email's domain accept email?
- Free email: is it gmail.com, yahoo.com, ...?
- Website: does https://{domain} answer? What's its status code and <title>?

Both network checks run at the same time. Failures become lines in
enrichment_errors; this step never raises.
"""

import asyncio
import html
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

import dns.asyncresolver
import dns.exception
import dns.resolver
import httpx
from sqlalchemy.orm import Session

from triage.constants import FREE_EMAIL_DOMAINS
from triage.models import LeadEvent
from triage.schemas import Enrichment
from triage.security import FetchError, UnsafeURLError, safe_get

MX_TIMEOUT_SECONDS = 5.0
WEBSITE_TIMEOUT_SECONDS = 5.0  # per scheme attempt (https, then http): connect + redirects + read
CACHE_SECONDS = 600  # 10 minutes
TITLE_RE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)

Clock = Callable[[], float]


# --- Results of the two checks ---------------------------------------------------------------


@dataclass
class MxCheck:
    domain_valid: bool
    mx_hosts: list[str]
    error: str | None
    ms: int


@dataclass
class WebsiteCheck:
    website_live: bool
    status_code: int | None = None
    title: str | None = None
    error: str | None = None
    scheme: str | None = None  # "https" or "http": which one worked
    final_url: str | None = None
    connected_ip: str | None = None
    redirects: list[str] = field(default_factory=list)
    ms: int = 0


@dataclass
class EnrichmentResult:
    enrichment: Enrichment
    details: dict[str, Any]  # extra facts for the trace (MX hosts, redirects, cache hits...)
    duration_ms: int


# --- MX check -----------------------------------------------------------------------------------


async def lookup_mx(domain: str) -> list[tuple[int, str]]:
    """Ask DNS for the domain's mail servers as (priority, host). (Replaced in tests.)"""
    answer = await dns.asyncresolver.resolve(domain, "MX", lifetime=MX_TIMEOUT_SECONDS)
    return [(record.preference, record.exchange.to_text(omit_final_dot=True)) for record in answer]


async def check_mx(domain: str) -> MxCheck:
    started = time.monotonic()

    def done(valid: bool, hosts: list[str], error: str | None) -> MxCheck:
        return MxCheck(valid, hosts, error, int((time.monotonic() - started) * 1000))

    try:
        records = await lookup_mx(domain)
    except dns.resolver.NXDOMAIN:
        return done(False, [], "mx: domain does not exist")
    except dns.resolver.NoAnswer:
        return done(False, [], "mx: no MX records")
    except dns.resolver.NoNameservers:
        return done(False, [], "mx: DNS servers could not answer")
    except dns.exception.Timeout:
        return done(False, [], "mx: lookup timed out")
    except dns.exception.DNSException as exc:
        return done(False, [], f"mx: lookup failed ({type(exc).__name__})")

    hosts = [host for _, host in sorted(records)]
    if not hosts:
        return done(False, [], "mx: no MX records")
    if hosts == ["."]:
        # "Null MX" (RFC 7505): the domain says it accepts no email at all.
        return done(False, hosts, "mx: domain accepts no email (null MX)")
    return done(True, hosts, None)


# --- Website check ----------------------------------------------------------------------------


def extract_title(body: str) -> str | None:
    match = TITLE_RE.search(body)
    if not match:
        return None
    title = " ".join(html.unescape(match.group(1)).split())  # decode &amp; and squash spaces
    return title[:200] or None


def is_same_site(final_host: str, domain: str) -> bool:
    """True if final_host is the domain itself or one of its subdomains.

    acme.io -> www.acme.io  (same site)    acme.io -> app.acme.io      (same site)
    www.acme.io -> acme.io  (same site)    acme.io -> hugedomains.com  (different!)
    """
    final = final_host.lower().rstrip(".").removeprefix("www.")
    base = domain.lower().rstrip(".").removeprefix("www.")
    return final == base or final.endswith("." + base)


async def check_website(domain: str, client: httpx.AsyncClient) -> WebsiteCheck:
    """Try https://domain, and only if it can't connect at all, http://domain."""
    started = time.monotonic()
    failures: list[str] = []

    for scheme in ("https", "http"):
        try:
            async with asyncio.timeout(WEBSITE_TIMEOUT_SECONDS):
                result = await safe_get(client, f"{scheme}://{domain}/")
        except UnsafeURLError as exc:
            # Refused by the SSRF guard. Don't try http: it would point to the same place.
            return WebsiteCheck(False, error=f"website: {exc}", ms=_ms_since(started))
        except FetchError as exc:
            # e.g. the name doesn't resolve. http would fail the same way.
            return WebsiteCheck(False, error=f"website: {exc}", ms=_ms_since(started))
        except (httpx.TransportError, TimeoutError) as exc:
            # Couldn't connect / TLS failed / too slow: try the next scheme.
            failures.append(f"{scheme} failed ({type(exc).__name__})")
            continue
        except (httpx.InvalidURL, httpx.HTTPError) as exc:
            # e.g. a redirect to a malformed URL, or a broken compressed body.
            return WebsiteCheck(False, error=f"website: {type(exc).__name__}", ms=_ms_since(started))

        final_host = httpx.URL(result.final_url).host
        if not is_same_site(final_host, domain):
            # e.g. freightpulse.com -> hugedomains.com: a parked / for-sale domain,
            # not the company's own live website.
            live = False
            error: str | None = f"website: redirects to another domain ({final_host}), possibly parked"
        else:
            live = result.status_code < 500  # 403/404 still prove the site exists
            error = None if live else f"website: HTTP {result.status_code}"
        return WebsiteCheck(
            website_live=live,
            status_code=result.status_code,
            title=extract_title(result.body),
            error=error,
            scheme=scheme,
            final_url=result.final_url,
            connected_ip=result.connected_ip,
            redirects=result.redirects,
            ms=_ms_since(started),
        )

    return WebsiteCheck(False, error="website: " + "; ".join(failures), ms=_ms_since(started))


def _ms_since(started: float) -> int:
    return int((time.monotonic() - started) * 1000)


# --- 10-minute cache ----------------------------------------------------------------------------
# Lives in this server instance's memory only. It helps when a CSV has many leads from
# the same domain; it's gone when Vercel recycles the instance.

_cache: dict[tuple[str, str], tuple[float, Any]] = {}


def clear_cache() -> None:
    _cache.clear()


async def _cached(kind: str, domain: str, compute: Callable[[], Awaitable[Any]], clock: Clock) -> tuple[Any, bool]:
    """Return (value, cache_hit)."""
    key = (kind, domain)
    entry = _cache.get(key)
    if entry is not None and entry[0] > clock():
        return entry[1], True
    value = await compute()
    _cache[key] = (clock() + CACHE_SECONDS, value)
    return value, False


# --- The main function --------------------------------------------------------------------------


async def enrich(
    email: str | None,
    company_domain: str | None,
    client: httpx.AsyncClient | None = None,
    clock: Clock = time.monotonic,
) -> EnrichmentResult:
    """Run both checks at the same time. Never raises."""
    if client is None:
        # trust_env=False: ignore proxy settings, so we really connect to the checked address.
        async with httpx.AsyncClient(timeout=WEBSITE_TIMEOUT_SECONDS, trust_env=False) as own_client:
            return await _enrich(email, company_domain, own_client, clock)
    return await _enrich(email, company_domain, client, clock)


async def _enrich(
    email: str | None, company_domain: str | None, client: httpx.AsyncClient, clock: Clock
) -> EnrichmentResult:
    email_domain = email.rsplit("@", 1)[1].lower() if email and "@" in email else None
    domain = company_domain.lower() if company_domain else None

    async def mx_task() -> tuple[MxCheck, bool] | None:
        if email_domain is None:
            return None  # nothing to check
        return await _cached("mx", email_domain, lambda: check_mx(email_domain), clock)

    async def website_task() -> tuple[WebsiteCheck, bool] | None:
        if domain is None:
            return None
        return await _cached("website", domain, lambda: check_website(domain, client), clock)

    started = time.monotonic()
    # gather = run both at the same time. return_exceptions=True: an unexpected bug in one
    # check comes back as a value instead of crashing the whole step.
    mx_outcome, web_outcome = await asyncio.gather(mx_task(), website_task(), return_exceptions=True)

    enrichment = Enrichment(is_free_email=(email_domain in FREE_EMAIL_DOMAINS) if email_domain else None)
    details: dict[str, Any] = {"mx": None, "website": None}

    if isinstance(mx_outcome, BaseException):
        enrichment.domain_valid = False
        enrichment.enrichment_errors.append(f"mx: unexpected error ({type(mx_outcome).__name__})")
    elif mx_outcome is not None:
        mx, hit = mx_outcome
        enrichment.domain_valid = mx.domain_valid
        if mx.error:
            enrichment.enrichment_errors.append(mx.error)
        details["mx"] = {"domain": email_domain, "mx_hosts": mx.mx_hosts, "ms": mx.ms, "cache_hit": hit}

    if isinstance(web_outcome, BaseException):
        enrichment.website_live = False
        enrichment.enrichment_errors.append(f"website: unexpected error ({type(web_outcome).__name__})")
    elif web_outcome is not None:
        web, hit = web_outcome
        enrichment.website_live = web.website_live
        enrichment.website_status_code = web.status_code
        enrichment.website_title = web.title
        if web.error:
            enrichment.enrichment_errors.append(web.error)
        details["website"] = {
            "domain": domain,
            "scheme": web.scheme,
            "final_url": web.final_url,
            "connected_ip": web.connected_ip,
            "redirects": web.redirects,
            "ms": web.ms,
            "cache_hit": hit,
        }

    return EnrichmentResult(enrichment, details, int((time.monotonic() - started) * 1000))


# --- Saving the trace ---------------------------------------------------------------------------


def save_enrichment_event(session: Session, lead_id: uuid.UUID, result: EnrichmentResult) -> None:
    """Write one lead_events row for this step, then commit."""
    session.add(
        LeadEvent(
            lead_id=lead_id,
            step="enrich",
            payload={"enrichment": result.enrichment.model_dump(), "details": result.details},
            duration_ms=result.duration_ms,
        )
    )
    session.commit()
