"""Test that MCP tools forward user identity to the REST API."""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.provider import AccessToken

from reasons_service.mcp import _headers


def _make_access_token(expires_at=None, subject="alice@example.com"):
    """Build an AccessToken as the provider's load_access_token would."""
    return AccessToken(
        token="mcp-user-token-abc",
        client_id="test-client",
        scopes=[],
        expires_at=expires_at,
        subject=subject,
    )


def _provider_returning(access_token):
    provider = MagicMock()
    provider.load_access_token = AsyncMock(return_value=access_token)
    return provider


def _verify(token_value="mcp-user-token-abc"):
    """Run _verify_mcp_access_token to completion, returning its result."""
    from reasons_service.auth import _verify_mcp_access_token

    return asyncio.run(_verify_mcp_access_token(token_value))


def test_headers_uses_mcp_access_token_when_present():
    token = AccessToken(
        token="mcp-user-token-abc",
        client_id="test-client",
        scopes=[],
        subject="alice@example.com",
    )
    user = MagicMock()
    user.access_token = token
    ctx_token = auth_context_var.set(user)
    try:
        result = _headers()
    finally:
        auth_context_var.reset(ctx_token)

    assert result == {"Authorization": "Bearer mcp-user-token-abc"}


def test_headers_falls_back_to_api_key_when_no_mcp_context():
    with patch("reasons_service.mcp.settings") as mock_settings:
        mock_settings.api_key = "static-key-123"
        result = _headers()
    assert result == {"Authorization": "Bearer static-key-123"}


def test_headers_returns_empty_when_no_auth():
    with patch("reasons_service.mcp.settings") as mock_settings:
        mock_settings.api_key = ""
        result = _headers()
    assert result == {}


# --- MCP access token expiry verification ---


def test_verify_rejects_token_without_expires_at():
    """A token with no expires_at must not pass the expiry check."""
    provider = _provider_returning(_make_access_token(expires_at=None))
    with patch("reasons_service.mcp._provider", provider):
        result = _verify()
    assert result is None


def test_verify_rejects_expired_token():
    provider = _provider_returning(_make_access_token(expires_at=int(time.time()) - 10))
    with patch("reasons_service.mcp._provider", provider):
        result = _verify()
    assert result is None


def test_verify_accepts_unexpired_token():
    provider = _provider_returning(_make_access_token(expires_at=int(time.time()) + 3600))
    with patch("reasons_service.mcp._provider", provider):
        result = _verify()
    assert result == "alice@example.com"


def test_verify_returns_none_without_provider():
    with patch("reasons_service.mcp._provider", None):
        result = _verify()
    assert result is None
