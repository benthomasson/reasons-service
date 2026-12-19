"""Tests for MCP OAuth refresh-token loading, focusing on expiry enforcement."""

import asyncio
import time
from unittest.mock import MagicMock, patch

from mcp.shared.auth import OAuthClientInformationFull

from reasons_service.mcp_auth import ReasonsOAuthProvider


def _make_client(client_id: str = "client-1") -> OAuthClientInformationFull:
    return OAuthClientInformationFull(
        client_id=client_id,
        redirect_uris=["https://client.example.com/callback"],
        token_endpoint_auth_method="none",
    )


def _make_row(client_id: str = "client-1", expires_at: int | None = None):
    row = MagicMock()
    row.token = "refresh-token-abc"
    row.client_id = client_id
    row.scopes = ["reasons:read"]
    row.expires_at = expires_at
    row.subject = "alice@example.com"
    return row


def _make_session(row):
    """Build an async session mock whose get() awaits to `row`."""
    session = MagicMock()

    async def _get(*args, **kwargs):
        return row

    session.get = _get

    ctx = MagicMock()

    async def _aenter(*args, **kwargs):
        return session

    async def _aexit(*args, **kwargs):
        return None

    ctx.__aenter__ = _aenter
    ctx.__aexit__ = _aexit
    return ctx


def _load(provider, client, token):
    return asyncio.run(provider.load_refresh_token(client, token))


def _make_provider():
    return ReasonsOAuthProvider(
        google_client_id="google-id",
        google_client_secret="google-secret",
        callback_url="https://example.com/callback",
    )


def test_load_refresh_token_rejects_expired_token():
    provider = _make_provider()
    row = _make_row(expires_at=int(time.time()) - 100)

    with patch("reasons_service.mcp_auth.async_session", return_value=_make_session(row)):
        result = _load(provider, _make_client(), row.token)

    assert result is None


def test_load_refresh_token_accepts_unexpired_token():
    provider = _make_provider()
    row = _make_row(expires_at=int(time.time()) + 1000)

    with patch("reasons_service.mcp_auth.async_session", return_value=_make_session(row)):
        result = _load(provider, _make_client(), row.token)

    assert result is not None
    assert result.token == row.token
    assert result.client_id == "client-1"
    assert result.expires_at == row.expires_at


def test_load_refresh_token_accepts_legacy_token_without_expiry():
    """Refresh tokens issued before expires_at was populated have no expiry."""
    provider = _make_provider()
    row = _make_row(expires_at=None)

    with patch("reasons_service.mcp_auth.async_session", return_value=_make_session(row)):
        result = _load(provider, _make_client(), row.token)

    assert result is not None
    assert result.expires_at is None


def test_load_refresh_token_rejects_wrong_client():
    provider = _make_provider()
    row = _make_row(client_id="other-client", expires_at=int(time.time()) + 1000)

    with patch("reasons_service.mcp_auth.async_session", return_value=_make_session(row)):
        result = _load(provider, _make_client(), row.token)

    assert result is None


def test_load_refresh_token_rejects_missing_token():
    provider = _make_provider()

    with patch("reasons_service.mcp_auth.async_session", return_value=_make_session(None)):
        result = _load(provider, _make_client(), "unknown-token")

    assert result is None
