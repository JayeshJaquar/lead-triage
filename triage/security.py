"""SSRF guard: our server may only fetch addresses on the public internet.

Lead text comes from strangers, so the website we fetch is chosen by a stranger.
Before every request (and every redirect) we:
  1. check the URL itself (http/https only, normal port, no user:password@),
  2. look up the host's IP addresses and refuse if ANY of them is private/internal,
  3. connect to exactly the address we checked ("pinning"), so the name can't be
     switched to an internal address between our check and the real request.
"""

import asyncio
import ipaddress
import socket
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import httpx

DEFAULT_PORTS = {"http": 80, "https": 443}
REDIRECT_CODES = {301, 302, 303, 307, 308}
USER_AGENT = "LeadTriageBot/1.0"


class FetchError(Exception):
    """The website couldn't be fetched (e.g. the name doesn't resolve)."""


class UnsafeURLError(FetchError):
    """The URL points somewhere we refuse to go (internal address, odd port, ...)."""


# --- 1. Is this IP address on the public internet? -------------------------------------------


def is_public_ip(ip: str) -> bool:
    try:
        address = ipaddress.ip_address(ip)
    except ValueError:
        return False  # not a plain IP (e.g. IPv6 with a "%en0" zone) -> refuse
    # "::ffff:127.0.0.1" is IPv4 127.0.0.1 written as IPv6. Judge the IPv4 inside.
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
        address = address.ipv4_mapped
    if (
        address.is_private  # 10.x, 172.16-31.x, 192.168.x, fc00::/7, ...
        or address.is_loopback  # 127.x, ::1 (this machine)
        or address.is_link_local  # 169.254.x (cloud metadata!), fe80::
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified  # 0.0.0.0, ::
    ):
        return False
    return address.is_global  # also rejects 100.64/10, documentation ranges, ...


# --- 2. Is the URL itself acceptable? --------------------------------------------------------


def check_url(url: httpx.URL) -> None:
    if url.scheme not in DEFAULT_PORTS:
        raise UnsafeURLError(f"scheme {url.scheme!r} not allowed")
    if url.userinfo:
        raise UnsafeURLError("URLs with user:password@ are not allowed")
    if url.port is not None and url.port != DEFAULT_PORTS[url.scheme]:
        raise UnsafeURLError(f"port {url.port} not allowed")
    if not url.raw_host:
        raise UnsafeURLError("URL has no host")


# --- 3. Look up the host and refuse internal addresses ---------------------------------------


async def _lookup(host: str, port: int) -> list[str]:
    """Ask the system resolver for the host's IP addresses. (Replaced in tests.)"""
    loop = asyncio.get_running_loop()
    infos = await loop.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return [str(info[4][0]) for info in infos]


async def resolve_public_ips(host: str, port: int) -> list[str]:
    """Return the host's addresses, IPv4 first. Refuse if ANY address is not public."""
    try:
        ipaddress.ip_address(host)
        addresses = [host]  # already an IP: no lookup needed, but still checked below
    except ValueError:
        try:
            addresses = await _lookup(host, port)
        except OSError as exc:  # socket.gaierror: name doesn't exist, no DNS, ...
            raise FetchError(f"could not resolve {host}") from exc

    unique: list[str] = []
    for ip in addresses:
        if not is_public_ip(ip):
            raise UnsafeURLError(f"blocked unsafe address {ip} for {host}")
        if ip not in unique:
            unique.append(ip)
    if not unique:
        raise FetchError(f"no addresses found for {host}")
    # IPv4 first: some servers (e.g. Vercel functions) may have no outbound IPv6,
    # which would make working sites look dead if we tried IPv6 first.
    return sorted(unique, key=lambda ip: ":" in ip)


# --- 4. Fetch a URL safely --------------------------------------------------------------------


@dataclass
class FetchResult:
    status_code: int
    final_url: str
    connected_ip: str  # the checked address that actually answered
    redirects: list[str] = field(default_factory=list)
    body: str = ""  # at most max_bytes, only for HTML pages


async def safe_get(
    client: httpx.AsyncClient, url: str, *, max_redirects: int = 3, max_bytes: int = 200_000
) -> FetchResult:
    """GET a URL, checking every hop (including redirects) with the rules above."""
    current = httpx.URL(url)
    redirects: list[str] = []
    while True:
        check_url(current)
        host = current.raw_host.decode("ascii")
        ips = await resolve_public_ips(host, current.port or DEFAULT_PORTS[current.scheme])
        async with _pinned(client, "GET", current, host, ips) as (response, ip):
            status = response.status_code
            location = response.headers.get("location")
            is_redirect = status in REDIRECT_CODES and location
            body = "" if is_redirect or not _is_html(response) else await _read_limited(response, max_bytes)

        if status in REDIRECT_CODES and location:
            if len(redirects) >= max_redirects:
                raise UnsafeURLError(f"too many redirects (more than {max_redirects})")
            current = current.join(location)  # relative "/about" -> full URL
            redirects.append(str(current))
            continue  # the new target is checked again at the top of the loop

        return FetchResult(status, str(current), ip, redirects, body)


@dataclass
class PostResult:
    status_code: int
    connected_ip: str
    body_snippet: str  # start of the reply, at most max_response_bytes


async def safe_post(
    client: httpx.AsyncClient, url: str, payload: Any, *, max_response_bytes: int = 2000
) -> PostResult:
    """POST JSON to a URL with the same checks as safe_get.

    Redirects are NOT followed: re-sending a POST somewhere new is risky, so a 3xx
    reply is simply returned (and the caller records it as "not delivered").
    """
    target = httpx.URL(url)
    check_url(target)
    host = target.raw_host.decode("ascii")
    ips = await resolve_public_ips(host, target.port or DEFAULT_PORTS[target.scheme])
    async with _pinned(
        client, "POST", target, host, ips, json_body=payload, accept="application/json, */*"
    ) as (response, ip):
        snippet = await _read_limited(response, max_response_bytes)
        return PostResult(response.status_code, ip, snippet)


@asynccontextmanager
async def _pinned(
    client: httpx.AsyncClient,
    method: str,
    url: httpx.URL,
    host: str,
    ips: list[str],
    *,
    json_body: Any = None,
    accept: str = "text/html,*/*;q=0.8",
) -> AsyncIterator[tuple[httpx.Response, str]]:
    """Open a response from one of the CHECKED addresses, trying the next on a connection error.

    Used as:  async with _pinned(...) as (response, ip): ...
    The response is always closed afterwards.
    """
    last_error: Exception | None = None
    for ip in ips:
        request = client.build_request(
            method,
            url.copy_with(host=ip),  # connect to this exact address...
            headers={"Host": host, "User-Agent": USER_AGENT, "Accept": accept},
            json=json_body,
            extensions={"sni_hostname": host},  # ...but verify TLS for the real domain
        )
        try:
            response = await client.send(request, stream=True)
        except (httpx.ConnectError, httpx.ConnectTimeout) as exc:
            last_error = exc
            continue  # this address didn't answer (nothing was sent): try the next checked one
        try:
            yield response, ip
        finally:
            await response.aclose()
        return
    assert last_error is not None
    raise last_error


def _is_html(response: httpx.Response) -> bool:
    content_type = response.headers.get("content-type", "")
    return not content_type or "html" in content_type.lower()


async def _read_limited(response: httpx.Response, max_bytes: int) -> str:
    """Read at most max_bytes of the (decompressed) body, then stop."""
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        chunks.append(chunk)
        size += len(chunk)
        if size >= max_bytes:
            break  # stop downloading: we have enough to find a <title>
    data = b"".join(chunks)[:max_bytes]
    try:
        return data.decode(response.encoding or "utf-8", errors="replace")
    except LookupError:  # the site declared an unknown charset
        return data.decode("utf-8", errors="replace")
