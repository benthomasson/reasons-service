"""Tests for MCP OAuth provider client binding of access tokens (issue #141).

`load_authorization_code` and `load_refresh_token` already reject tokens that
belong to a different client. `load_access_token` must expose the same
client binding for callers that know the client identity, while still
accepting the MCP SDK's token-only call (bearer/revocation paths have no
client context).
"""

import os
import time
from contextlib import asynccontextmanager
from unittest.mock import patch

import pytest

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite://")
os.environ.setdefault("DATABASE_URL_SYNC", "sqlite://")

from reasons_service.mcp_auth import ReasonsOAuthProvider  # noqa: E402

CLIENT_A = "client-a"
CLIENT_B = "client-b"


def _row(token: str, client_id: str, expires_at: int | None = None):
    """A minimal McpAccessToken-like row."""
    from reasons_service.db.models import McpAccessToken

    return McpAccessToken(
        token=token,
        client_id=client_id,
        scopes=["reasons:read"],
        expires_at=expires_at if expires_at is not None else int(time.time()) + 3600,
        resource=None,
        subject="alice@example.com",
    )


@pytest.fixture
def provider():
    return ReasonsOAuthProvider(
        google_client_id="test-google-client",
        google_client_secret="test-google-secret",
        callback_url="https://example.test/oauth/callback",
    )


def _session_returning(row):
    """Build an async_session() replacement whose session.get() returns `row`."""

    class _Session:
        async def get(self, _model, _pk):
            return row

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    @asynccontextmanager
    async def _factory():
        yield _Session()

    return _factory


class TestLoadAccessTokenClientBinding:
    """load_access_token enforces client_id when one is supplied."""

    @pytest.mark.asyncio
    async def test_returns_token_when_client_id_matches(self, provider):
        with patch("reasons_service.mcp_auth.async_session", _session_returning(_row("tok", CLIENT_A))):
            access = await provider.load_access_token("tok", client_id=CLIENT_A)
        assert access is not None
        assert access.client_id == CLIENT_A

    @pytest.mark.asyncio
    async def test_rejects_token_issued_to_different_client(self, provider):
        """A token bound to client A must not load for client B."""
        with patch("reasons_service.mcp_auth.async_session", _session_returning(_row("tok", CLIENT_A))):
            access = await provider.load_access_token("tok", client_id=CLIENT_B)
        assert access is None

    @pytest.mark.asyncio
    async def test_returns_token_without_client_id_for_sdk_callers(self, provider):
        """The MCP SDK calls load_access_token(token) with no client context."""
        with patch("reasons_service.mcp_auth.async_session", _session_returning(_row("tok", CLIENT_A))):
            access = await provider.load_access_token("tok")
        assert access is not None
        assert access.client_id == CLIENT_A

    @pytest.mark.asyncio
    async def test_returns_none_for_missing_token(self, provider):
        with patch("reasons_service.mcp_auth.async_session", _session_returning(None)):
            assert await provider.load_access_token("missing") is None
            assert await provider.load_access_token("missing", client_id=CLIENT_A) is None

    @pytest.mark.asyncio
    async def test_sdk_token_verifier_still_works(self, provider):
        """ProviderTokenVerifier (used by the SDK's bearer middleware) passes only the token."""
        from mcp.server.auth.provider import ProviderTokenVerifier

        with patch("reasons_service.mcp_auth.async_session", _session_returning(_row("tok", CLIENT_A))):
            verifier = ProviderTokenVerifier(provider)
            access = await verifier.verify_token("tok")
        assert access is not None
        assert access.client_id == CLIENT_A


class TestClientBindingSymmetry:
    """The three loaders apply the same client-binding rule."""

    @pytest.mark.asyncio
    async def test_load_refresh_token_still_binds_client(self, provider):
        from mcp.shared.auth import OAuthClientInformationFull

        from reasons_service.db.models import McpRefreshToken

        row = McpRefreshToken(
            token="refresh-tok",
            client_id=CLIENT_A,
            scopes=["reasons:read"],
            subject="alice@example.com",
        )

        client_a = OAuthClientInformationFull(client_id=CLIENT_A, redirect_uris=["https://a.example/cb"])
        client_b = OAuthClientInformationFull(client_id=CLIENT_B, redirect_uris=["https://b.example/cb"])

        with patch("reasons_service.mcp_auth.async_session", _session_returning(row)):
            assert (await provider.load_refresh_token(client_a, "refresh-tok")) is not None
            assert (await provider.load_refresh_token(client_b, "refresh-tok")) is None
