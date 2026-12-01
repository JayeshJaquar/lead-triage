"""Tests for the SSRF guard. No network: DNS and websites are faked."""

import asyncio
import socket
from collections.abc import AsyncIterator, Callable

import httpx
import pytest

from triage import security
from triage.security import (
    FetchError,
    UnsafeURLError,
    check_url,
    is_public_ip,
    resolve_public_ips,
    safe_get,
)

PUBLIC_IP = "93.184.215.14"
PUBLIC_IP_2 = "93.184.215.15"


def fake_dns(mapping: dict[str, list[str]]) -> Callable[[str, int], object]:
    async def lookup(host: str, port: int) -> list[str]:
        if host not in mapping:
            raise socket.gaierror("name not known")
        return mapping[host]

    return lookup


def client_for(handler: Callable[[httpx.Request], object]) -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))  # type: ignore[arg-type]


# --- is_public_ip ------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "ip",
    [
        "127.0.0.1",  # this machine
        "10.1.2.3",  # private network
        "172.16.0.1",
        "192.168.1.1",
        "169.254.169.254",  # cloud metadata
        "100.64.0.1",  # carrier-grade NAT
        "0.0.0.0",
        "224.0.0.1",  # multicast
        "::1",
        "fe80::1",
        "fc00::1",
        "::ffff:127.0.0.1",  # IPv4 loopback disguised as IPv6
        "not-an-ip",
    ],
)
def test_internal_addresses_are_blocked(ip: str) -> None:
    assert not is_public_ip(ip)


@pytest.mark.parametrize("ip", ["8.8.8.8", PUBLIC_IP, "2606:4700::1111"])
def test_public_addresses_are_allowed(ip: str) -> None:
    assert is_public_ip(ip)


# --- check_url ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "url", ["ftp://example.com/", "http://user:pw@example.com/", "http://example.com:6379/"]
)
def test_bad_urls_are_rejected(url: str) -> None:
    with pytest.raises(UnsafeURLError):
        check_url(httpx.URL(url))


def test_normal_url_is_accepted() -> None:
    check_url(httpx.URL("https://example.com/about"))


# --- resolve_public_ips ---------------------------------------------------------------------------


def test_one_private_address_blocks_the_whole_name(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(security, "_lookup", fake_dns({"sneaky.com": [PUBLIC_IP, "10.0.0.5"]}))
    with pytest.raises(UnsafeURLError, match="10.0.0.5"):
        asyncio.run(resolve_public_ips("sneaky.com", 443))


def test_addresses_are_ordered_ipv4_first(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(security, "_lookup", fake_dns({"example.com": ["2606:4700::1", PUBLIC_IP]}))
    assert asyncio.run(resolve_public_ips("example.com", 443)) == [PUBLIC_IP, "2606:4700::1"]


def test_unknown_name_is_a_fetch_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(security, "_lookup", fake_dns({}))
    with pytest.raises(FetchError, match="could not resolve"):
        asyncio.run(resolve_public_ips("nope.invalid", 443))


def test_ip_literal_is_checked_without_lookup() -> None:
    with pytest.raises(UnsafeURLError, match="169.254.169.254"):
        asyncio.run(resolve_public_ips("169.254.169.254", 80))


# --- safe_get ---------------------------------------------------------------------------------------


@pytest.fixture
def dns_ok(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        security,
        "_lookup",
        fake_dns(
            {
                "example.com": [PUBLIC_IP],
                "two.example.com": [PUBLIC_IP, PUBLIC_IP_2],
                "internal.example.com": ["10.0.0.5"],
            }
        ),
    )


def test_request_is_pinned_to_the_checked_ip(dns_ok: None) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, html="<title>Hi</title>")

    async def run() -> security.FetchResult:
        async with client_for(handler) as client:
            return await safe_get(client, "https://example.com/")

    result = asyncio.run(run())
    request = seen[0]
    assert request.url.host == PUBLIC_IP  # connected to the checked address
    assert request.headers["host"] == "example.com"  # but asked for the real site
    assert request.extensions["sni_hostname"] == "example.com"  # and TLS checks the real name
    assert result.connected_ip == PUBLIC_IP


def test_next_address_is_tried_on_connect_error(dns_ok: None) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == PUBLIC_IP:
            raise httpx.ConnectError("refused")
        return httpx.Response(200, html="ok")

    async def run() -> security.FetchResult:
        async with client_for(handler) as client:
            return await safe_get(client, "https://two.example.com/")

    assert asyncio.run(run()).connected_ip == PUBLIC_IP_2


def test_all_addresses_failing_raises_connect_error(dns_ok: None) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    async def run() -> None:
        async with client_for(handler) as client:
            await safe_get(client, "https://two.example.com/")

    with pytest.raises(httpx.ConnectError):
        asyncio.run(run())


def test_redirect_to_internal_address_is_blocked(dns_ok: None) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "http://internal.example.com/admin"})

    async def run() -> None:
        async with client_for(handler) as client:
            await safe_get(client, "https://example.com/")

    with pytest.raises(UnsafeURLError, match="10.0.0.5"):
        asyncio.run(run())


def test_too_many_redirects(dns_ok: None) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(302, headers={"location": "/again"})

    async def run() -> None:
        async with client_for(handler) as client:
            await safe_get(client, "https://example.com/")

    with pytest.raises(UnsafeURLError, match="too many redirects"):
        asyncio.run(run())
    assert len(seen) == 4  # the first request + 3 allowed redirects


def test_body_reading_stops_at_limit(dns_ok: None) -> None:
    chunks_sent = 0

    async def huge_body() -> AsyncIterator[bytes]:
        nonlocal chunks_sent
        for _ in range(16):  # 16 x 64 KB = 1 MB on offer
            chunks_sent += 1
            yield b"a" * 65_536

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-type": "text/html"}, content=huge_body())

    async def run() -> security.FetchResult:
        async with client_for(handler) as client:
            return await safe_get(client, "https://example.com/")

    result = asyncio.run(run())
    assert len(result.body) == 200_000
    assert chunks_sent < 16  # we stopped downloading early
