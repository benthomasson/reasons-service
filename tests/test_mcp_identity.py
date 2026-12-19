"""Test that MCP tools forward user identity to the REST API."""

from unittest.mock import MagicMock, patch

from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.provider import AccessToken

from reasons_service.db.models import McpAccessToken
from reasons_service.mcp import _headers
from reasons_service.mcp_auth import ReasonsOAuthProvider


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


# --- Provider-backed identity (McpAccessToken row -> load_access_token -> context) ---


class _FakeSession:
    """Async context manager standing in for a real database session."""

    def __init__(self, get_result=None):
        self._get_result = get_result

    async def get(self, entity, key):
        return self._get_result

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _make_row(**overrides) -> McpAccessToken:
    """Build an McpAccessToken row as the OAuth provider would persist it."""
    defaults = dict(
        token="row-backed-token-xyz",
        client_id="test-client",
        scopes=["reasons:read"],
        expires_at=None,
        resource=None,
        subject="alice@example.com",
    )
    defaults.update(overrides)
    return McpAccessToken(**defaults)


def test_headers_uses_token_loaded_from_mcp_access_token_row():
    """End-to-end identity boundary: a persisted McpAccessToken row is loaded
    by the provider and the resulting access token is what tool calls send."""
    import asyncio
    import time

    provider = ReasonsOAuthProvider(
        google_client_id="google-client-id",
        google_client_secret="google-client-secret",
        callback_url="https://reasons.example.com/mcp/oauth/callback",
    )
    row = _make_row(
        token="row-backed-token-xyz",
        expires_at=int(time.time()) + 3600,
        scopes=["reasons:read", "reasons:review"],
    )

    with patch(
        "reasons_service.mcp_auth.async_session",
        return_value=_FakeSession(get_result=row),
    ):
        access = asyncio.run(provider.load_access_token("row-backed-token-xyz"))

    assert access is not None
    assert access.token == "row-backed-token-xyz"
    assert access.scopes == ["reasons:read", "reasons:review"]
    assert access.subject == "alice@example.com"

    user = MagicMock()
    user.access_token = access
    ctx_token = auth_context_var.set(user)
    try:
        result = _headers()
    finally:
        auth_context_var.reset(ctx_token)

    assert result == {"Authorization": "Bearer row-backed-token-xyz"}


def test_load_access_token_returns_none_for_missing_row():
    import asyncio

    provider = ReasonsOAuthProvider(
        google_client_id="google-client-id",
        google_client_secret="google-client-secret",
        callback_url="https://reasons.example.com/mcp/oauth/callback",
    )

    with patch(
        "reasons_service.mcp_auth.async_session",
        return_value=_FakeSession(get_result=None),
    ):
        access = asyncio.run(provider.load_access_token("unknown-token"))

    assert access is None
