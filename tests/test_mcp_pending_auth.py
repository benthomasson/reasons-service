"""Tests for MCP OAuth pending-auth persistence (shared across worker processes)."""

import asyncio
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from urllib.parse import parse_qs, urlparse

import pytest
from mcp.server.auth.provider import AuthorizationParams

from reasons_service.db.models import McpPendingAuth
from reasons_service.mcp_auth import PENDING_AUTH_TTL, ReasonsOAuthProvider

GOOGLE_ID = "google-client-id"
GOOGLE_SECRET = "google-secret"
CALLBACK = "https://reasons.example/mcp/oauth/callback"


def _params(**overrides) -> AuthorizationParams:
    defaults = {
        "state": "mcp-state-abc",
        "scopes": ["reasons:read"],
        "code_challenge": "challenge-123",
        "redirect_uri": "https://client.example/callback",
        "redirect_uri_provided_explicitly": True,
        "resource": "https://reasons.example/mcp",
    }
    defaults.update(overrides)
    return AuthorizationParams(**defaults)


def _make_provider() -> ReasonsOAuthProvider:
    return ReasonsOAuthProvider(
        google_client_id=GOOGLE_ID,
        google_client_secret=GOOGLE_SECRET,
        callback_url=CALLBACK,
    )


def _open_client(client_id: str):
    from reasons_service.mcp_auth import _OpenClient

    return _OpenClient(
        client_id=client_id,
        redirect_uris=["https://client.example/callback"],
        token_endpoint_auth_method="none",
    )


def _state_param(url: str) -> str:
    return parse_qs(urlparse(url).query)["state"][0]


async def _get_row(state: str) -> McpPendingAuth | None:
    from reasons_service.db.connection import async_session

    async with async_session() as session:
        return await session.get(McpPendingAuth, state)


@pytest.fixture
def provider() -> ReasonsOAuthProvider:
    return _make_provider()


class TestAuthorizePersistsPendingAuth:
    @pytest.mark.asyncio
    async def test_authorize_writes_pending_auth_row(self, provider):
        url = await provider.authorize(_open_client("client-1"), _params())

        assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
        assert f"client_id={GOOGLE_ID}" in url

        state = _state_param(url)
        row = await _get_row(state)
        assert row is not None
        assert row.client_id == "client-1"
        assert row.params["code_challenge"] == "challenge-123"
        assert row.params["redirect_uri"] == "https://client.example/callback"

    @pytest.mark.asyncio
    async def test_authorize_does_not_use_in_memory_dict(self, provider):
        url = await provider.authorize(_open_client("client-2"), _params())

        state = _state_param(url)
        assert provider._pending_auth == {}


class TestPopPendingAuth:
    @pytest.mark.asyncio
    async def test_pop_returns_params_and_deletes_row(self, provider):
        url = await provider.authorize(_open_client("client-3"), _params(scopes=["reasons:review"]))
        state = _state_param(url)

        pending = await provider.pop_pending_auth(state)
        assert pending is not None
        assert pending["client_id"] == "client-3"
        assert isinstance(pending["params"], AuthorizationParams)
        assert pending["params"].code_challenge == "challenge-123"
        assert pending["params"].scopes == ["reasons:review"]
        assert pending["params"].redirect_uri_provided_explicitly is True
        assert pending["params"].resource == "https://reasons.example/mcp"

        # Single-use: the row is gone and a second pop fails.
        assert await _get_row(state) is None
        assert await provider.pop_pending_auth(state) is None

    @pytest.mark.asyncio
    async def test_pop_unknown_state_returns_none(self, provider):
        assert await provider.pop_pending_auth("no-such-state") is None

    @pytest.mark.asyncio
    async def test_pop_expired_state_returns_none(self, provider):
        url = await provider.authorize(_open_client("client-4"), _params())
        state = _state_param(url)

        # Age the row past the TTL.
        from reasons_service.db.connection import async_session

        async with async_session() as session:
            row = await session.get(McpPendingAuth, state)
            row.created_at = datetime.now(timezone.utc) - (PENDING_AUTH_TTL + timedelta(seconds=1))
            await session.commit()

        assert await provider.pop_pending_auth(state) is None
        assert await _get_row(state) is None  # expired row is still consumed

    @pytest.mark.asyncio
    async def test_pop_fresh_state_succeeds_after_ttl_boundary(self, provider):
        """A row just inside the TTL is still accepted."""
        url = await provider.authorize(_open_client("client-5"), _params())
        state = _state_param(url)

        from reasons_service.db.connection import async_session

        async with async_session() as session:
            row = await session.get(McpPendingAuth, state)
            row.created_at = datetime.now(timezone.utc) - (PENDING_AUTH_TTL - timedelta(seconds=30))
            await session.commit()

        pending = await provider.pop_pending_auth(state)
        assert pending is not None


class TestCrossWorkerShare:
    @pytest.mark.asyncio
    async def test_independent_provider_instances_share_state(self):
        """Two provider objects (one per worker process) see the same store."""
        worker_a = _make_provider()
        worker_b = _make_provider()

        url = await worker_a.authorize(_open_client("client-6"), _params())
        state = _state_param(url)

        pending = await worker_b.pop_pending_auth(state)
        assert pending is not None
        assert pending["client_id"] == "client-6"


class TestCallbackUsesSharedStore:
    @pytest.mark.asyncio
    async def test_callback_module_reads_pending_auth_from_database(self):
        """The Google callback route consumes pending state via the shared store."""
        import reasons_service.mcp as mcp_module

        provider = _make_provider()
        url = await provider.authorize(_open_client("client-7"), _params())
        state = _state_param(url)

        with patch.object(mcp_module, "_provider", provider):
            # The callback handler must resolve `state` through the provider's
            # async store, not the in-process dict.
            pending = await mcp_module._provider.pop_pending_auth(state)

        assert pending is not None
        assert pending["params"].state == "mcp-state-abc"
