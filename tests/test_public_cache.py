"""Tests for the public API cache invalidation and error handling (issue #109).

Covers:
- Error masking: belief lookup failures return 500, unknown nodes return 404.
- Cache-Control headers use the configured TTL (REASONS_PUBLIC_CACHE_MAX_AGE).
- POST /public/{domain}/cache/purge — manual force-invalidation endpoint.
- CDN purge helpers in reasons_service.cache (fire_purge / purge_cache).
- Mutation handlers fire the purge hook (invalidation on belief state change).
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from reasons_service.api import public as public_api
from reasons_service.config import settings
from reasons_service.db.connection import get_session

DOMAIN_ID = UUID("00000000-0000-0000-0000-000000000001")
DOMAIN_NAME = "public-domain"


def _mock_session():
    session = AsyncMock()
    return session


def _domain_row():
    d = MagicMock()
    d.id = DOMAIN_ID
    d.name = DOMAIN_NAME
    d.description = "test domain"
    return d


def _domain_result():
    result = MagicMock()
    result.scalar_one_or_none.return_value = _domain_row()
    return result


@pytest.fixture
def public_app():
    app = FastAPI()
    app.include_router(public_api.router)
    return app


@pytest.fixture
def client(public_app):
    session = _mock_session()
    session.execute.return_value = _domain_result()
    public_app.dependency_overrides[get_session] = lambda: session
    return TestClient(public_app)


def _mock_show_node(detail):
    m = MagicMock()
    m.return_value = detail
    return m


BELIEF_DETAIL = {
    "id": "b1",
    "text": "Some belief",
    "truth_value": "IN",
    "source": "",
    "source_url": "",
    "justifications": [],
    "dependents": [],
    "metadata": {},
}


# ---------------------------------------------------------------------------
# Error masking: server errors must be 500, not silently masked as 404
# ---------------------------------------------------------------------------


class TestBeliefErrorCodes:
    def test_unknown_belief_returns_404(self, client):
        """KeyError from show_node (node missing) maps to 404."""
        with patch.object(public_api.rms_api, "show_node", side_effect=KeyError("b1")):
            resp = client.get(f"/public/{DOMAIN_NAME}/belief/b1.json")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Belief not found"

    def test_filtered_belief_returns_404(self, client):
        """PermissionError from show_node (access tags) maps to 404."""
        with patch.object(public_api.rms_api, "show_node", side_effect=PermissionError("hidden")):
            resp = client.get(f"/public/{DOMAIN_NAME}/belief/b1.json")
        assert resp.status_code == 404

    def test_server_error_returns_500_not_404(self, client):
        """Any other failure (DB down, etc.) is a 500 — previously masked as 404."""
        with patch.object(
            public_api.rms_api, "show_node", side_effect=Exception("connection refused")
        ):
            resp = client.get(f"/public/{DOMAIN_NAME}/belief/b1.json")
        assert resp.status_code == 500
        assert resp.json()["detail"] == "Failed to load belief"

    def test_server_error_does_not_leak_details(self, client):
        with patch.object(
            public_api.rms_api, "show_node", side_effect=Exception("postgres://user:pw@h/db")
        ):
            resp = client.get(f"/public/{DOMAIN_NAME}/belief/b1.json")
        assert resp.status_code == 500
        assert "postgres" not in resp.json()["detail"]

    def test_server_error_logs_exception(self, client, caplog):
        with patch.object(
            public_api.rms_api, "show_node", side_effect=RuntimeError("db timeout")
        ):
            with caplog.at_level("ERROR", logger="reasons_service.api.public"):
                resp = client.get(f"/public/{DOMAIN_NAME}/belief/b1.json")
        assert resp.status_code == 500
        assert "Failed to load belief" in caplog.text

    def test_explain_error_returns_500(self, client):
        """Failure while explaining a found belief is a server error, not 404."""
        with patch.object(public_api.rms_api, "show_node", _mock_show_node(BELIEF_DETAIL)), \
             patch.object(public_api.rms_api, "explain_node", side_effect=Exception("boom")):
            resp = client.get(f"/public/{DOMAIN_NAME}/belief/b1.json")
        assert resp.status_code == 500

    def test_html_view_unknown_belief_returns_404(self, client):
        with patch.object(public_api.rms_api, "show_node", side_effect=KeyError("b1")):
            resp = client.get(f"/public/{DOMAIN_NAME}/belief/b1")
        assert resp.status_code == 404

    def test_html_view_server_error_returns_500(self, client):
        with patch.object(public_api.rms_api, "show_node", side_effect=Exception("db down")):
            resp = client.get(f"/public/{DOMAIN_NAME}/belief/b1")
        assert resp.status_code == 500


# ---------------------------------------------------------------------------
# Cache-Control headers use the configured TTL
# ---------------------------------------------------------------------------


class TestCacheHeaders:
    def test_cache_control_uses_configured_max_age(self, client):
        with patch.object(public_api.rms_api, "show_node", _mock_show_node(BELIEF_DETAIL)), \
             patch.object(public_api.rms_api, "explain_node", return_value={"explanation": ""}):
            resp = client.get(f"/public/{DOMAIN_NAME}/belief/b1.json")
        assert resp.status_code == 200
        assert resp.headers["cache-control"] == f"public, max-age={settings.public_cache_max_age}"

    def test_default_ttl_is_300(self):
        assert settings.public_cache_max_age == 300

    def test_beliefs_json_sends_cache_headers(self, client):
        with patch.object(public_api.rms_api, "list_nodes", return_value={"nodes": []}):
            resp = client.get(f"/public/{DOMAIN_NAME}/beliefs.json")
        assert resp.status_code == 200
        assert resp.headers["cache-control"].startswith("public, max-age=")


# ---------------------------------------------------------------------------
# Manual force-invalidation endpoint: POST /public/{domain}/cache/purge
# ---------------------------------------------------------------------------


class TestPurgeEndpoint:
    def _authorized(self):
        """Patch verify_auth (module attribute) to grant access."""
        user = MagicMock()
        user.identity = "admin"
        return patch.object(public_api, "verify_auth", new=AsyncMock(return_value=user))

    def test_purge_unconfigured_returns_503(self, client):
        with self._authorized(), \
             patch.object(public_api.settings, "cdn_purge_url", ""), \
             patch.object(public_api.settings, "cdn_purge_token", ""), \
             patch("reasons_service.cache.purge_cache", new=AsyncMock(return_value=True)):
            resp = client.post(f"/public/{DOMAIN_NAME}/cache/purge")
        assert resp.status_code == 503
        assert "not configured" in resp.json()["detail"]

    def test_purge_missing_token_returns_503(self, client):
        """URL set but token missing is still unconfigured."""
        with self._authorized(), \
             patch.object(public_api.settings, "cdn_purge_url", "https://cdn.example/purge"), \
             patch.object(public_api.settings, "cdn_purge_token", ""), \
             patch("reasons_service.cache.purge_cache", new=AsyncMock(return_value=True)):
            resp = client.post(f"/public/{DOMAIN_NAME}/cache/purge")
        assert resp.status_code == 503

    def test_purge_success(self, client):
        with self._authorized(), \
             patch.object(public_api.settings, "cdn_purge_url", "https://cdn.example/purge"), \
             patch.object(public_api.settings, "cdn_purge_token", "tok"), \
             patch("reasons_service.cache.purge_cache", new=AsyncMock(return_value=True)) as m:
            resp = client.post(f"/public/{DOMAIN_NAME}/cache/purge")
        assert resp.status_code == 200
        assert resp.json() == {"status": "purged", "domain": DOMAIN_NAME}
        m.assert_awaited_once_with(DOMAIN_ID)

    def test_purge_failure_returns_502(self, client):
        with self._authorized(), \
             patch.object(public_api.settings, "cdn_purge_url", "https://cdn.example/purge"), \
             patch.object(public_api.settings, "cdn_purge_token", "tok"), \
             patch("reasons_service.cache.purge_cache", new=AsyncMock(return_value=False)):
            resp = client.post(f"/public/{DOMAIN_NAME}/cache/purge")
        assert resp.status_code == 502

    def test_purge_requires_auth(self, client):
        """Unauthenticated requests are rejected (verify_auth raises 401)."""
        from fastapi import HTTPException

        async def _raise(*a, **k):
            raise HTTPException(status_code=401, detail="Not authenticated")

        with patch.object(public_api, "verify_auth", new=_raise), \
             patch.object(public_api.settings, "cdn_purge_url", "https://cdn.example/purge"), \
             patch.object(public_api.settings, "cdn_purge_token", "tok"), \
             patch("reasons_service.cache.purge_cache", new=AsyncMock(return_value=True)) as m:
            resp = client.post(f"/public/{DOMAIN_NAME}/cache/purge")
        assert resp.status_code == 401
        m.assert_not_awaited()


# ---------------------------------------------------------------------------
# CDN purge helpers (reasons_service.cache)
# ---------------------------------------------------------------------------


class TestCacheModule:
    def test_purge_disabled_without_config(self):
        from reasons_service import cache as cache_mod

        with patch.object(cache_mod.settings, "cdn_purge_url", ""), \
             patch.object(cache_mod.settings, "cdn_purge_token", ""):
            assert cache_mod.purge_enabled() is False
            assert asyncio.run(cache_mod.purge_cache(DOMAIN_ID)) is False

    def test_purge_enabled_with_config(self):
        from reasons_service import cache as cache_mod

        with patch.object(cache_mod.settings, "cdn_purge_url", "https://cdn.example/purge"), \
             patch.object(cache_mod.settings, "cdn_purge_token", "tok"):
            assert cache_mod.purge_enabled() is True

    def test_purge_posts_purge_everything(self):
        """Purge sends POST with bearer token and purge_everything payload."""
        from reasons_service import cache as cache_mod
        import urllib.request
        from unittest.mock import patch as _patch

        captured = {}

        class _FakeResponse:
            def __init__(self, status):
                self.status = status

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

        def _fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["data"] = req.data
            captured["headers"] = dict(req.headers)
            captured["method"] = req.get_method()
            return _FakeResponse(200)

        with patch.object(cache_mod.settings, "cdn_purge_url", "https://cdn.example/purge"), \
             patch.object(cache_mod.settings, "cdn_purge_token", "tok"):
            with _patch.object(urllib.request, "urlopen", _fake_urlopen):
                ok = asyncio.run(cache_mod.purge_cache(DOMAIN_ID))
        assert ok is True
        assert captured["url"] == "https://cdn.example/purge"
        assert b"purge_everything" in captured["data"]
        assert captured["method"] == "POST"
        assert "Bearer tok" in captured["headers"]["Authorization"]

    def test_purge_never_raises(self):
        """Purge failures (network errors) are logged, not raised."""
        from reasons_service import cache as cache_mod
        import urllib.request
        from unittest.mock import patch as _patch

        def _boom(req, timeout=None):
            raise OSError("network unreachable")

        with patch.object(cache_mod.settings, "cdn_purge_url", "https://cdn.example/purge"), \
             patch.object(cache_mod.settings, "cdn_purge_token", "tok"):
            with _patch.object(urllib.request, "urlopen", _boom):
                ok = asyncio.run(cache_mod.purge_cache(DOMAIN_ID))
        assert ok is False

    def test_fire_purge_schedules_background_task(self):
        """fire_purge schedules purge_cache without blocking the caller."""
        from reasons_service import cache as cache_mod

        called = []

        async def _fake_purge(domain_id=None):
            called.append(domain_id)
            return True

        async def _run():
            with patch.object(cache_mod, "purge_cache", _fake_purge):
                cache_mod.fire_purge(DOMAIN_ID)
                assert called == []  # not awaited synchronously
                await cache_mod.drain()

        asyncio.run(_run())
        assert called == [DOMAIN_ID]


# ---------------------------------------------------------------------------
# Mutations fire the invalidation hook
# ---------------------------------------------------------------------------


class TestMutationInvalidationHooks:
    def _mutation_app(self):
        """Minimal app exposing the data router with auth/RBAC mocked."""
        from reasons_service.api import data as data_api
        from reasons_service.rbac import Role, UserInfo
        from starlette.middleware.base import BaseHTTPMiddleware

        app = FastAPI()
        app.include_router(data_api.router)

        user = UserInfo(identity="admin@x.com", role=Role.ADMIN)

        class InjectUserMiddleware(BaseHTTPMiddleware):
            async def dispatch(self, request, call_next):
                request.state.user = user
                return await call_next(request)

        app.add_middleware(InjectUserMiddleware)
        return app, user

    def test_import_beliefs_fires_purge(self):
        from reasons_service.api import data as data_api

        app, user = self._mutation_app()
        session = _mock_session()
        app.dependency_overrides[get_session] = lambda: session

        client = TestClient(app)
        with patch.object(data_api.rms_api, "get_status", return_value={"nodes": []}), \
             patch.object(data_api.rms_api, "add_node", return_value={}), \
             patch("reasons_service.cache.fire_purge") as fire, \
             patch.object(data_api, "fire_audit"):
            resp = client.post(
                f"/api/domains/{DOMAIN_ID}/import/beliefs",
                json={"claims": [{"id": "b1", "text": "t", "status": "IN"}]},
            )
        assert resp.status_code == 200, resp.text
        fire.assert_called_once_with(DOMAIN_ID)

    def test_set_belief_tags_fires_purge(self):
        from reasons_service.api import data as data_api

        app, user = self._mutation_app()
        session = _mock_session()
        app.dependency_overrides[get_session] = lambda: session

        client = TestClient(app)
        with patch.object(data_api, "_validate_tags", new=AsyncMock()), \
             patch.object(data_api.rms_api, "trace_access_tags", return_value={"direct_tags": []}), \
             patch.object(data_api.rms_api, "set_access_tags", return_value={"ok": True}), \
             patch("reasons_service.cache.fire_purge") as fire, \
             patch.object(data_api, "fire_audit"):
            resp = client.put(
                f"/api/domains/{DOMAIN_ID}/beliefs/b1/tags",
                json={"access_tags": ["t1"]},
            )
        assert resp.status_code == 200, resp.text
        fire.assert_called_once_with(DOMAIN_ID)

    def test_review_proposal_approval_fires_purge(self):
        from reasons_service.api import data as data_api

        app, user = self._mutation_app()
        session = _mock_session()

        proposal = MagicMock()
        proposal.id = UUID("00000000-0000-0000-0000-000000000002")
        proposal.domain_id = DOMAIN_ID
        proposal.status = "pending"
        proposal.proposal_type = "retract"
        proposal.target_node_id = "b1"
        proposal.proposed_text = None
        proposal.review_notes = None
        proposal.reviewed_by = None
        proposal.reviewed_at = None
        proposal.snapshot_json = {"truth_value": "IN", "text": "old"}

        result = MagicMock()
        result.scalar_one_or_none.return_value = proposal
        session.execute.return_value = result
        app.dependency_overrides[get_session] = lambda: session

        client = TestClient(app)
        with patch.object(data_api, "_check_drift", return_value=None), \
             patch.object(data_api, "_apply_mutation", return_value={"retracted": ["b1"]}), \
             patch("reasons_service.cache.fire_purge") as fire, \
             patch.object(data_api, "fire_audit"):
            resp = client.put(
                f"/api/domains/{DOMAIN_ID}/beliefs/proposed/{proposal.id}",
                json={"status": "approved"},
            )
        assert resp.status_code == 200, resp.text
        assert resp.json()["applied"] is True
        fire.assert_called_once_with(DOMAIN_ID)

    def test_rejected_proposal_does_not_fire_purge(self):
        """No belief state change — no purge."""
        from reasons_service.api import data as data_api

        app, user = self._mutation_app()
        session = _mock_session()

        proposal = MagicMock()
        proposal.id = UUID("00000000-0000-0000-0000-000000000003")
        proposal.domain_id = DOMAIN_ID
        proposal.status = "pending"
        proposal.review_notes = None
        proposal.reviewed_by = None
        proposal.reviewed_at = None

        result = MagicMock()
        result.scalar_one_or_none.return_value = proposal
        session.execute.return_value = result
        app.dependency_overrides[get_session] = lambda: session

        client = TestClient(app)
        with patch("reasons_service.cache.fire_purge") as fire, \
             patch.object(data_api, "fire_audit"):
            resp = client.put(
                f"/api/domains/{DOMAIN_ID}/beliefs/proposed/{proposal.id}",
                json={"status": "rejected"},
            )
        assert resp.status_code == 200, resp.text
        fire.assert_not_called()

    def test_upsert_reasons_fires_purge(self):
        """Importing/upserting a network invalidates the public cache."""
        from reasons_service.api import domains as domains_api
        from reasons_service.rbac import Role, UserInfo
        from starlette.middleware.base import BaseHTTPMiddleware

        app = FastAPI()
        app.include_router(domains_api.router)

        user = UserInfo(identity="admin@x.com", role=Role.ADMIN)

        class InjectUserMiddleware(BaseHTTPMiddleware):
            async def dispatch(self, request, call_next):
                request.state.user = user
                return await call_next(request)

        app.add_middleware(InjectUserMiddleware)

        session = _mock_session()
        domain_row = MagicMock()
        domain_row.id = DOMAIN_ID
        domain_row.name = DOMAIN_NAME
        domain_row.description = "test"
        result = MagicMock()
        result.scalar_one_or_none.return_value = domain_row
        session.execute.return_value = result
        app.dependency_overrides[get_session] = lambda: session

        client = TestClient(app)
        with patch.object(domains_api, "_load_network_from_upload", return_value=MagicMock()), \
             patch.object(domains_api.rms_api, "upsert_network",
                          return_value={"added": 1, "updated": 0, "total": 1}), \
             patch("reasons_service.cache.fire_purge") as fire, \
             patch.object(domains_api, "fire_audit"):
            resp = client.post(
                f"/api/domains/{DOMAIN_ID}/import-reasons",
                files={"file": ("reasons.db", b"", "application/octet-stream")},
            )
        assert resp.status_code == 200, resp.text
        fire.assert_called_once_with(DOMAIN_ID)
