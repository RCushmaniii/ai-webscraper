"""
Regression tests for the 2026-12-02 incident.

What happened: one IP (134.122.173.200) sent ~1,000 POSTs to the analysis
router's endpoints, which had no login check. ~850 hit /analysis/url, which
fetched any URL with no host check (SSRF), and each successful call also spent
OpenAI budget. The volume exhausted the Upstash quota, Upstash replied
"database temporarily rate-limited", and the app limiter -- written to fail
open -- then let every request through.

Each class below pins one of those three failures shut.
"""

import uuid

import httpx
import pytest
from fastapi.testclient import TestClient

from app.core import url_safety
from app.core.url_safety import UnsafeURLError, assert_public_url, safe_get


# ---------------------------------------------------------------------------
# SSRF: caller-supplied URLs must resolve to public addresses only
# ---------------------------------------------------------------------------

@pytest.fixture
def fake_dns(monkeypatch):
    table = {
        "public.example": ["93.184.216.34"],
        "localhost": ["127.0.0.1"],
        "internal.example": ["10.0.0.5"],
        "mixed.example": ["93.184.216.34", "192.168.1.10"],
        "metadata.example": ["169.254.169.254"],
    }

    def resolve(host):
        if host not in table:
            import socket
            raise socket.gaierror("not found")
        return table[host]

    monkeypatch.setattr(url_safety, "_resolve", resolve)
    return table


class TestAssertPublicUrl:
    @pytest.mark.parametrize(
        "url",
        [
            "http://127.0.0.1:10000/api/v1/health/",
            "http://169.254.169.254/hetzner/v1/userdata",
            "http://10.0.0.1/",
            "http://172.18.0.1/",
            "http://192.168.0.1/",
            "http://0.0.0.0:10000/",
            "http://[::1]/",
            "http://[::ffff:127.0.0.1]/",
            "http://100.64.0.1/",  # CGNAT
            "http://localhost/",
            "http://internal.example/",
            "http://metadata.example/",
            "http://mixed.example/",  # one private answer is enough to refuse
            "http://does-not-resolve.example/",
            "ftp://public.example/",
            "file:///etc/passwd",
            "http://user:pass@public.example/",
            "http:///no-host",
        ],
    )
    async def test_refuses(self, fake_dns, url):
        with pytest.raises(UnsafeURLError):
            await assert_public_url(url)

    @pytest.mark.parametrize("url", ["https://public.example/page", "http://93.184.216.34/"])
    async def test_allows_public(self, fake_dns, url):
        await assert_public_url(url)


class TestSafeGet:
    @pytest.fixture
    def mock_transport(self, monkeypatch):
        """Route safe_get's AsyncClient through a MockTransport."""
        routes = {}

        def handler(request: httpx.Request):
            return routes[str(request.url)]()

        real_client = httpx.AsyncClient

        def client_factory(*args, **kwargs):
            kwargs["transport"] = httpx.MockTransport(handler)
            return real_client(*args, **kwargs)

        monkeypatch.setattr(url_safety.httpx, "AsyncClient", client_factory)
        return routes

    async def test_fetches_public_page(self, fake_dns, mock_transport):
        mock_transport["https://public.example/"] = lambda: httpx.Response(200, html="<title>ok</title>")
        final, text = await safe_get("https://public.example/")
        assert final == "https://public.example/"
        assert "ok" in text

    async def test_redirect_into_private_address_is_refused(self, fake_dns, mock_transport):
        # The bypass a plain follow_redirects=True client allows.
        mock_transport["https://public.example/"] = lambda: httpx.Response(
            302, headers={"location": "http://169.254.169.254/latest/meta-data/"}
        )
        with pytest.raises(UnsafeURLError):
            await safe_get("https://public.example/")

    async def test_redirect_loop_is_bounded(self, fake_dns, mock_transport):
        mock_transport["https://public.example/"] = lambda: httpx.Response(
            302, headers={"location": "https://public.example/"}
        )
        with pytest.raises(UnsafeURLError, match="redirects"):
            await safe_get("https://public.example/")

    async def test_oversized_body_is_refused(self, fake_dns, mock_transport):
        mock_transport["https://public.example/"] = lambda: httpx.Response(200, content=b"x" * 2048)
        with pytest.raises(UnsafeURLError, match="too large"):
            await safe_get("https://public.example/", max_bytes=1024)


# ---------------------------------------------------------------------------
# Rate limiter: a broken backend must degrade to a local limit, never to none
# ---------------------------------------------------------------------------

class _ThrottledUpstash:
    """Behaves like Upstash did during the attack."""

    def __init__(self):
        self.calls = 0

    async def check_rate_limit(self, key, limit, window):
        self.calls += 1
        raise RuntimeError(
            "Your database has been temporarily rate-limited, please contact support@upstash.com"
        )


class _HangingUpstash:
    async def check_rate_limit(self, key, limit, window):
        import asyncio
        await asyncio.sleep(30)


class TestLimiterNeverFailsOpen:
    @pytest.fixture(autouse=True)
    def _reset_breaker(self, monkeypatch):
        from app.middleware import rate_limiter
        monkeypatch.setattr(rate_limiter, "_upstash_down_until", 0.0)

    async def test_upstash_error_still_enforces_the_limit(self, monkeypatch):
        from app.middleware import rate_limiter

        monkeypatch.setattr(rate_limiter, "_upstash_limiter", _ThrottledUpstash())
        results = [(await rate_limiter._enforce("ip:203.0.113.50", "free"))[0] for _ in range(15)]
        # Free tier is 10/min: the first 10 pass, the rest are refused.
        assert results[:10] == [True] * 10
        assert not any(results[10:])

    async def test_failed_upstash_is_skipped_during_cooldown(self, monkeypatch):
        from app.middleware import rate_limiter

        broken = _ThrottledUpstash()
        monkeypatch.setattr(rate_limiter, "_upstash_limiter", broken)
        for _ in range(5):
            await rate_limiter._enforce("ip:203.0.113.51", "free")
        # One failed call opens the breaker; the rest go straight to the local limiter.
        assert broken.calls == 1

    async def test_slow_upstash_times_out_to_local(self, monkeypatch):
        from app.middleware import rate_limiter

        monkeypatch.setattr(rate_limiter, "_upstash_limiter", _HangingUpstash())
        monkeypatch.setattr(rate_limiter, "UPSTASH_TIMEOUT_SECONDS", 0.05)
        allowed, _, _ = await rate_limiter._enforce("ip:203.0.113.52", "free")
        assert allowed is True


@pytest.fixture(scope="module")
def client():
    from app.main import app

    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


class TestForgedSubRotation:
    def test_minting_a_new_sub_per_request_does_not_escape_the_ip_bucket(self, client):
        import jwt

        codes = []
        for _ in range(14):
            token = jwt.encode({"sub": str(uuid.uuid4())}, "attacker-key", algorithm="HS256")
            r = client.post(
                "/api/v1/crawls/",
                json={},
                headers={"Authorization": f"Bearer {token}", "X-Forwarded-For": "198.51.100.99"},
            )
            codes.append(r.status_code)
        assert 429 in codes, codes


# ---------------------------------------------------------------------------
# Analysis router: nothing anonymous, ad-hoc tools admin-only
# ---------------------------------------------------------------------------

Z = "00000000-0000-0000-0000-000000000000"
ADMIN_ONLY = [
    ("GET", "/api/v1/analysis/status"),
    ("GET", "/api/v1/analysis/tasks"),
    ("POST", "/api/v1/analysis/page"),
    ("POST", "/api/v1/analysis/url"),
    ("POST", "/api/v1/analysis/images/alt-text"),
    ("POST", f"/api/v1/analysis/crawl/{Z}/analyze"),
    ("GET", f"/api/v1/analysis/crawl/{Z}/usage"),
    ("POST", "/api/v1/analysis/content-quality"),
    ("POST", "/api/v1/analysis/seo-recommendations"),
    ("POST", "/api/v1/analysis/meta-description"),
    ("POST", "/api/v1/analysis/categorize"),
    ("POST", "/api/v1/analysis/extract-topics"),
    ("GET", f"/api/v1/analysis/crawl/{Z}/images"),
]
USER_REPORT = [
    ("GET", f"/api/v1/analysis/crawl/{Z}/report"),
    ("POST", f"/api/v1/analysis/crawl/{Z}/report"),
    ("GET", f"/api/v1/analysis/crawl/{Z}/report/export/pdf"),
    ("GET", f"/api/v1/analysis/crawl/{Z}/report/export/csv"),
]


class TestAnalysisAuthGate:
    @pytest.mark.parametrize("method,path", ADMIN_ONLY + USER_REPORT)
    def test_anonymous_is_rejected(self, client, method, path):
        r = client.request(method, path, json={} if method == "POST" else None)
        assert r.status_code in (401, 403), f"{method} {path} -> {r.status_code}"

    def test_every_analysis_route_is_covered(self):
        """A new analysis endpoint must be added to one of the lists above."""
        from app.api.routes.analysis import router

        known = {(m, p.replace(Z, "{crawl_id}").replace("/api/v1", "")) for m, p in ADMIN_ONLY + USER_REPORT}
        for route in router.routes:
            for method in route.methods - {"HEAD", "OPTIONS"}:
                assert (method, route.path) in known, f"untested analysis route {method} {route.path}"

    @pytest.mark.parametrize("method,path", ADMIN_ONLY)
    def test_non_admin_user_is_forbidden(self, client, method, path):
        from app.core.auth import get_current_user
        from app.main import app
        from app.models.models import User

        app.dependency_overrides[get_current_user] = lambda: User(
            id=uuid.uuid4(), email="free@example.com", is_admin=False
        )
        try:
            r = client.request(method, path, json={} if method == "POST" else None)
        finally:
            app.dependency_overrides.pop(get_current_user, None)
        assert r.status_code == 403, f"{method} {path} -> {r.status_code}"

    def test_admin_url_analysis_refuses_internal_address(self, client, monkeypatch):
        from app.core.auth import get_current_user
        from app.main import app
        from app.models.models import User

        app.dependency_overrides[get_current_user] = lambda: User(
            id=uuid.uuid4(), email="admin@example.com", is_admin=True
        )
        try:
            r = client.post("/api/v1/analysis/url", json={"url": "http://169.254.169.254/latest/meta-data/"})
        finally:
            app.dependency_overrides.pop(get_current_user, None)
        assert r.status_code == 400
        assert "public internet" in r.json()["detail"]


# ---------------------------------------------------------------------------
# Crawler: every request (redirect hops, link probes) passes the same guard
# ---------------------------------------------------------------------------

class TestCrawlerRequestGuard:
    def _with_transport(self, crawler, handler):
        """Swap the transport but keep the crawler's own client config and hooks."""
        hooks = crawler.client.event_hooks
        crawler.client = httpx.AsyncClient(
            transport=httpx.MockTransport(handler), follow_redirects=True, event_hooks=hooks
        )

    def test_crawler_client_carries_the_guard(self, make_crawler):
        crawler = make_crawler()
        assert crawler.client.event_hooks["request"], "crawler client lost its SSRF request hook"

    async def test_redirect_into_metadata_is_not_fetched(self, make_crawler, fake_dns):
        crawler = make_crawler()
        fetched = []

        def handler(request):
            fetched.append(str(request.url))
            if request.url.host == "public.example":
                return httpx.Response(302, headers={"location": "http://169.254.169.254/hetzner/v1/userdata"})
            return httpx.Response(200, text="instance-userdata")

        self._with_transport(crawler, handler)
        with pytest.raises(UnsafeURLError):
            await crawler._timed_get("https://public.example/")
        assert fetched == ["https://public.example/"]

    async def test_link_probe_to_internal_address_is_refused(self, make_crawler, fake_dns):
        crawler = make_crawler()
        crawler.rate_limiter.delay = 0
        probed = []

        def handler(request):
            probed.append(str(request.url))
            return httpx.Response(200)

        self._with_transport(crawler, handler)
        status, _latency, error = await crawler._probe_link("http://10.0.0.5:6379/")
        assert status == 0 and error
        assert probed == []

    async def test_public_page_still_fetches(self, make_crawler, fake_dns):
        crawler = make_crawler()
        self._with_transport(crawler, lambda r: httpx.Response(200, html="<h1>hi</h1>"))
        response, _timing = await crawler._timed_get("https://public.example/")
        assert response.status_code == 200
