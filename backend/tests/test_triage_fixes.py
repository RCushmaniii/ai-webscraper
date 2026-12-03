"""
Regression tests for the 2026-12-03 hardening batch: Sentry triage issues #120
(image analysis select) and #100 (transient Supabase gateway errors), plus the
audit follow-ups: global crawl cap, password change, route order, health cache,
no blocking DNS when filtering sitemap URLs.
"""

import asyncio
import io
import re
import uuid
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest
import respx
from fastapi.testclient import TestClient


@pytest.fixture(scope="module")
def client():
    from app.main import app

    with TestClient(app, raise_server_exceptions=False) as c:
        yield c


def _as(user_is_admin: bool):
    from app.core.auth import get_current_user
    from app.main import app
    from app.models.models import User

    user = User(id=uuid.uuid4(), email="person@example.com", is_admin=user_is_admin)
    app.dependency_overrides[get_current_user] = lambda: user
    return user


@pytest.fixture(autouse=True)
def _clear_overrides():
    yield
    from app.main import app

    app.dependency_overrides.clear()


# ---------------------------------------------------------------------------
# #120: the image analysis select must only name columns the table has
# ---------------------------------------------------------------------------

# public.image_analysis as read from production on 2026-12-03
# (information_schema.columns). Update this list with the migration that
# changes the table.
IMAGE_ANALYSIS_COLUMNS = {
    "id", "page_id", "crawl_id", "src_url", "current_alt_text", "suggested_alt_text",
    "is_decorative", "suggestion_confidence", "issues", "score", "created_at",
}


class TestImageAnalysisSelect:
    def test_select_names_only_real_columns(self):
        from app.api.routes.analysis import IMAGE_ANALYSIS_SELECT

        for part in IMAGE_ANALYSIS_SELECT.split(","):
            part = part.strip()
            column = part.split(":", 1)[1] if ":" in part else part  # PostgREST alias:column
            assert column in IMAGE_ANALYSIS_COLUMNS, f"image_analysis has no column {column!r}"

    def test_confidence_key_is_kept_for_callers(self):
        from app.api.routes.analysis import IMAGE_ANALYSIS_SELECT

        assert "confidence:suggestion_confidence" in IMAGE_ANALYSIS_SELECT


# ---------------------------------------------------------------------------
# #100: a Supabase gateway blip is transient, not an app bug
# ---------------------------------------------------------------------------

class TestTransientGatewayErrors:
    @pytest.mark.parametrize(
        "message",
        [
            "{'message': 'JSON could not be generated', 'code': 502, 'details': "
            "\"b'upstream connect error or disconnect/reset before headers. "
            "reset reason: remote connection failure, transport failure reason: "
            "delayed connect error: 111'\"}",
            "[Errno 111] Connection refused",
        ],
    )
    def test_gateway_failures_are_transient(self, message):
        from app.core.sentry_filtering import is_transient_network_error

        assert is_transient_network_error(Exception(message))

    def test_real_query_errors_are_still_reported(self):
        from app.core.sentry_filtering import is_transient_network_error

        assert not is_transient_network_error(
            Exception("{'code': '42703', 'message': 'column image_analysis.confidence does not exist'}")
        )


# ---------------------------------------------------------------------------
# Global crawl cap
# ---------------------------------------------------------------------------

class TestCrawlConcurrencyCap:
    @pytest.fixture
    def worker(self, monkeypatch):
        from app.services import worker

        statuses = {}
        db = MagicMock()

        def table(_name):
            q = MagicMock()

            def eq(_col, crawl_id):
                r = MagicMock()
                r.execute.return_value.data = (
                    [{"status": statuses[crawl_id]}] if crawl_id in statuses else []
                )
                return r

            q.select.return_value.eq.side_effect = eq
            return q

        db.table.side_effect = table
        monkeypatch.setattr(worker, "service_client", db)
        monkeypatch.setattr(worker, "_crawl_slots", None)
        return worker, statuses

    async def test_never_more_than_the_cap_at_once(self, worker, monkeypatch):
        worker, statuses = worker
        monkeypatch.setattr(worker, "MAX_CONCURRENT_CRAWLS", 2)
        running, peak = 0, 0

        async def fake_run(crawl_id):
            nonlocal running, peak
            running += 1
            peak = max(peak, running)
            await asyncio.sleep(0.02)
            running -= 1
            return {"crawl_id": crawl_id, "status": "completed"}

        monkeypatch.setattr(worker, "_run_crawl", fake_run)
        ids = [f"c{i}" for i in range(6)]
        for i in ids:
            statuses[i] = "queued"
        results = await asyncio.gather(*(worker.crawl_site(i) for i in ids))
        assert peak == 2
        assert all(r["status"] == "completed" for r in results)

    async def test_crawl_stopped_while_queued_does_not_start(self, worker, monkeypatch):
        worker, statuses = worker
        monkeypatch.setattr(worker, "MAX_CONCURRENT_CRAWLS", 1)
        started = []
        gate = asyncio.Event()

        async def fake_run(crawl_id):
            started.append(crawl_id)
            if crawl_id == "first":
                await gate.wait()
            return {"crawl_id": crawl_id, "status": "completed"}

        monkeypatch.setattr(worker, "_run_crawl", fake_run)
        statuses.update(first="queued", second="queued")
        t1 = asyncio.create_task(worker.crawl_site("first"))
        t2 = asyncio.create_task(worker.crawl_site("second"))
        await asyncio.sleep(0.01)
        statuses["second"] = "stopped"  # owner pressed Stop while it waited
        gate.set()
        await t1
        result = await t2
        assert started == ["first"]
        assert result["status"] == "skipped"


# ---------------------------------------------------------------------------
# Password change
# ---------------------------------------------------------------------------

AUTH = "https://supabase.test/auth/v1"


class TestChangePassword:
    @pytest.fixture(autouse=True)
    def _supabase(self, monkeypatch):
        from app.api.routes import users

        monkeypatch.setattr(users.supabase_client, "auth_url", AUTH, raising=False)
        monkeypatch.setattr(users.supabase_client, "supabase_key", "test-api-key", raising=False)

    def _post(self, client, current="old-password-1", new="new-password-1"):
        return client.post(
            "/api/v1/users/me/change-password",
            json={"current_password": current, "new_password": new},
        )

    @respx.mock
    def test_wrong_current_password_is_refused_and_nothing_is_updated(self, client):
        _as(False)
        respx.post(f"{AUTH}/token").mock(return_value=httpx.Response(400, json={"error": "invalid_grant"}))
        update = respx.put(f"{AUTH}/user")
        r = self._post(client)
        assert r.status_code == 400
        assert r.json()["detail"] == "Your current password is incorrect."
        assert not update.called

    @respx.mock
    def test_correct_password_updates_with_the_fresh_session(self, client):
        user = _as(False)
        signin = respx.post(f"{AUTH}/token").mock(
            return_value=httpx.Response(200, json={"access_token": "fresh-session"})
        )
        update = respx.put(f"{AUTH}/user").mock(return_value=httpx.Response(200, json={}))
        r = self._post(client)
        assert r.status_code == 200
        assert signin.calls.last.request.url.params["grant_type"] == "password"
        assert user.email in signin.calls.last.request.content.decode()
        assert update.calls.last.request.headers["authorization"] == "Bearer fresh-session"

    @respx.mock
    def test_supabase_refusal_message_reaches_the_user(self, client):
        _as(False)
        respx.post(f"{AUTH}/token").mock(return_value=httpx.Response(200, json={"access_token": "t"}))
        respx.put(f"{AUTH}/user").mock(
            return_value=httpx.Response(422, json={"msg": "Password is known to be weak and easy to guess"})
        )
        r = self._post(client)
        assert r.status_code == 400
        assert "weak" in r.json()["detail"]

    @pytest.mark.parametrize(
        "current,new,fragment",
        [("", "new-password-1", "current password"), ("old-password-1", "short", "at least 8"),
         ("same-password", "same-password", "different")],
    )
    def test_input_validation(self, client, current, new, fragment):
        _as(False)
        r = self._post(client, current, new)
        assert r.status_code == 400
        assert fragment in r.json()["detail"]


# ---------------------------------------------------------------------------
# Route order, health cache, sitemap filtering
# ---------------------------------------------------------------------------

class TestUsersRouteOrder:
    def test_audit_logs_is_not_swallowed_by_user_id(self):
        from app.api.routes.users import router

        paths = [r.path for r in router.routes if "GET" in r.methods]
        assert paths.index("/audit-logs") < paths.index("/{user_id}")


class TestSupabaseHealthCache:
    async def test_second_call_within_ttl_does_not_query(self, monkeypatch):
        from app.api.routes import health

        probe = AsyncMock(return_value={"status": "ok", "supabase": "reachable"})
        monkeypatch.setattr(health, "_supabase_health_probe", probe)
        monkeypatch.setattr(health, "_supabase_health_cache", {"at": 0.0, "body": None})
        await health.supabase_health_check()
        await health.supabase_health_check()
        assert probe.await_count == 1


class TestSitemapFilterHasNoBlockingDns:
    def test_should_crawl_url_does_not_resolve(self, make_crawler):
        crawler = make_crawler()
        with patch("socket.getaddrinfo", side_effect=AssertionError("blocking DNS in the event loop")):
            assert crawler._should_crawl_url("https://example.com/page") is True

    def test_literal_private_ip_is_still_refused(self, make_crawler):
        crawler = make_crawler()
        assert crawler._should_crawl_url("http://169.254.169.254/latest/") is False


# ---------------------------------------------------------------------------
# Pillow 13 with reportlab (PDF export is Pillow's only user)
# ---------------------------------------------------------------------------

class TestPdfImagePath:
    def test_reportlab_embeds_an_image_with_installed_pillow(self):
        from PIL import Image
        from reportlab.lib.utils import ImageReader
        from reportlab.pdfgen import canvas

        img = Image.new("RGB", (8, 8), (255, 106, 61))
        out = io.BytesIO()
        c = canvas.Canvas(out)
        c.drawImage(ImageReader(img), 10, 10, 8, 8)
        c.save()
        assert out.getvalue().startswith(b"%PDF")
