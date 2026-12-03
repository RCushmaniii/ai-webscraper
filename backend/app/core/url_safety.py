"""
Outbound-fetch safety (SSRF protection) for any code that fetches a URL a
caller supplied.

Why this exists: on 2026-12-02 an attacker hammered the then-unauthenticated
POST /analysis/url endpoint (~850 calls from one IP), using the server as a
fetch proxy -- ~500 of those were connection attempts to hosts that refused,
the signature of probing internal addresses. That endpoint called
httpx.get(url, follow_redirects=True) with no host check, so 127.0.0.1:10000,
Docker-network services and the cloud metadata service (169.254.169.254) were
all reachable from it.

Rules enforced here:
- http/https only, no credentials in the URL.
- The host must resolve, and EVERY address it resolves to must be globally
  routable (`ip.is_global`). That excludes loopback, RFC1918, link-local
  (metadata), CGNAT, multicast, reserved and unspecified (0.0.0.0, which
  reaches localhost on Linux). IPv4-mapped IPv6 is unwrapped first.
- Redirects are followed manually so each hop is re-validated; httpx's own
  follow_redirects would happily follow a public URL into 127.0.0.1.
- Response bodies are capped so a huge download cannot exhaust the 4 GB box.

Residual risk, accepted: DNS is resolved here and again by httpx at connect
time, so a DNS-rebinding host with a ~0s TTL could still swap answers between
the two lookups. Pinning the connection to the vetted IP would close it; the
only caller is now admin-only, so it is not worth the TLS/SNI complexity yet.

The crawler's HTTP client carries `make_request_guard()` as a request hook, so
every fetch it makes (pages, redirect hops, link probes) passes the same rule.
`Crawler._should_crawl_url` keeps an earlier queue-time check; keep the two in
agreement if either changes.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import time
from typing import Optional
from urllib.parse import urljoin, urlparse

import httpx

logger = logging.getLogger(__name__)

MAX_REDIRECTS = 5
MAX_RESPONSE_BYTES = 5 * 1024 * 1024  # 5 MB of HTML is far beyond any real page
DEFAULT_TIMEOUT = 15.0


class UnsafeURLError(ValueError):
    """The URL points somewhere the server must not fetch."""


def _ip_is_public(ip: ipaddress._BaseAddress) -> bool:
    # ::ffff:127.0.0.1 must be judged as 127.0.0.1.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return ip.is_global and not ip.is_multicast


def _resolve(host: str) -> list[str]:
    infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    return list({info[4][0] for info in infos})


async def assert_public_url(url: str) -> None:
    """Raise UnsafeURLError unless `url` is http(s) and every resolved address is public."""
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https"):
        raise UnsafeURLError("Only http and https URLs can be fetched.")
    if parsed.username or parsed.password:
        raise UnsafeURLError("URLs with embedded credentials are not allowed.")
    host = parsed.hostname
    if not host:
        raise UnsafeURLError("URL has no host.")

    # Literal IP: judge it directly, no DNS.
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not _ip_is_public(literal):
            raise UnsafeURLError("That address is not on the public internet.")
        return

    try:
        addresses = await asyncio.get_running_loop().run_in_executor(None, _resolve, host)
    except (socket.gaierror, UnicodeError) as e:
        raise UnsafeURLError(f"Could not resolve host {host}.") from e
    if not addresses:
        raise UnsafeURLError(f"Could not resolve host {host}.")
    for addr in addresses:
        if not _ip_is_public(ipaddress.ip_address(addr.split("%", 1)[0])):
            logger.warning("SSRF blocked: %s resolves to non-public %s", host, addr)
            raise UnsafeURLError("That address is not on the public internet.")


def make_request_guard(cache_ttl: float = 300.0):
    """
    httpx `event_hooks={"request": [...]}` hook that refuses non-public targets.

    httpx runs request hooks before EVERY request it sends, including each
    redirect hop of a follow_redirects client, so one hook covers page fetches,
    redirects and broken-link probes. It exists because the crawler only vetted
    the URL it queued: a public page redirecting to 169.254.169.254 was fetched
    and its body stored as an HTML snapshot the crawl owner can read, and link
    probes went to any URL a page linked to with no check at all.

    A host that passed is remembered for `cache_ttl` seconds per client so the
    DNS lookup does not inflate the TTFB the report presents as measured.
    """
    passed: dict[str, float] = {}

    async def guard(request: httpx.Request) -> None:
        host = request.url.host
        now = time.monotonic()
        if passed.get(host, 0.0) > now:
            return
        await assert_public_url(str(request.url))
        passed[host] = now + cache_ttl

    return guard


async def safe_get(
    url: str,
    *,
    timeout: float = DEFAULT_TIMEOUT,
    max_bytes: int = MAX_RESPONSE_BYTES,
    headers: Optional[dict] = None,
) -> tuple[str, str]:
    """
    GET a caller-supplied URL safely. Returns (final_url, text).

    Raises UnsafeURLError for a blocked target (including a redirect into one),
    httpx errors for network failures.
    """
    current = url
    async with httpx.AsyncClient(follow_redirects=False, timeout=timeout, headers=headers) as client:
        for _ in range(MAX_REDIRECTS + 1):
            await assert_public_url(current)
            async with client.stream("GET", current) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        raise UnsafeURLError("Redirect without a Location header.")
                    current = urljoin(current, location)
                    continue

                chunks: list[bytes] = []
                total = 0
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > max_bytes:
                        raise UnsafeURLError("Response is too large to analyse.")
                    chunks.append(chunk)
                body = b"".join(chunks)
                encoding = response.encoding or "utf-8"
                return current, body.decode(encoding, errors="replace")
    raise UnsafeURLError("Too many redirects.")
