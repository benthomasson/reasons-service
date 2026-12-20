"""Tests for centralized MCP access-token expiry enforcement.

The provider's load_access_token is the single expiry enforcement point,
shared by the /mcp SDK bearer middleware and auth.py:_verify_mcp_access_token
(the /api/* bearer path).
"""

import asyncio
import inspect
import time
from unittest.mock import AsyncMock, MagicMock, patch

from reasons_service.auth import _verify_mcp_access_token
from reasons_service.mcp_auth import ReasonsOAuthProvider


def _provider():
    return ReasonsOAuthProvider(
        google_client_id="client-id",
        google_client_secret="client-secret",
        callback_url="https://example.test/oauth/callback",
    )


def _row(expires_at=None, subject="alice@example.com", token="tok-1"):
    row = MagicMock()
    row.token = token
    row.client_id = "client-abc"
    row.scopes = ["reasons:read"]
    row.expires_at = expires_at
    row.resource = None
    row.subject = subject
    return row


def _patch_session_with_rows(rows_by_token):
    """Patch mcp_auth.async_session so session.get(McpAccessToken, t) returns rows_by_token.get(t)."""
    session = AsyncMock()
    session.get = AsyncMock(side_effect=lambda _model, token: rows_by_token.get(token))
    ctx = AsyncMock()
    ctx.__aenter__ = AsyncMock(return_value=session)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return patch("reasons_service.mcp_auth.async_session", return_value=ctx)


# --- Provider-level expiry enforcement (single locus) ---


class TestLoadAccessTokenExpiry:
    def test_expired_token_rejected(self):
        provider = _provider()
        rows = {"tok-1": _row(expires_at=int(time.time()) - 10)}
        with _patch_session_with_rows(rows):
            assert asyncio.run(provider.load_access_token("tok-1")) is None

    def test_token_expiring_exactly_now_rejected(self):
        provider = _provider()
        rows = {"tok-1": _row(expires_at=int(time.time()))}
        with _patch_session_with_rows(rows):
            assert asyncio.run(provider.load_access_token("tok-1")) is None

    def test_future_expiry_accepted(self):
        provider = _provider()
        rows = {"tok-1": _row(expires_at=int(time.time()) + 3600)}
        with _patch_session_with_rows(rows):
            access = asyncio.run(provider.load_access_token("tok-1"))
            assert access is not None
            assert access.subject == "alice@example.com"

    def test_missing_expires_at_is_non_expiring(self):
        provider = _provider()
        rows = {"tok-1": _row(expires_at=None)}
        with _patch_session_with_rows(rows):
            access = asyncio.run(provider.load_access_token("tok-1"))
            assert access is not None
            assert access.subject == "alice@example.com"

    def test_unknown_token_returns_none(self):
        provider = _provider()
        with _patch_session_with_rows({}):
            assert asyncio.run(provider.load_access_token("nope")) is None


# --- REST path delegates expiry to the provider ---


class TestVerifyMcpAccessTokenDelegates:
    def test_expired_token_rejected_via_provider(self):
        provider = _provider()
        rows = {"tok-1": _row(expires_at=int(time.time()) - 10)}
        with _patch_session_with_rows(rows), patch(
            "reasons_service.mcp._provider", provider
        ):
            assert asyncio.run(_verify_mcp_access_token("tok-1")) is None

    def test_valid_token_returns_subject(self):
        provider = _provider()
        rows = {"tok-1": _row(expires_at=int(time.time()) + 3600)}
        with _patch_session_with_rows(rows), patch(
            "reasons_service.mcp._provider", provider
        ):
            assert asyncio.run(_verify_mcp_access_token("tok-1")) == "alice@example.com"

    def test_no_provider_returns_none(self):
        with patch("reasons_service.mcp._provider", None):
            assert asyncio.run(_verify_mcp_access_token("tok-1")) is None

    def test_unknown_token_returns_none(self):
        provider = _provider()
        with _patch_session_with_rows({}), patch("reasons_service.mcp._provider", provider):
            assert asyncio.run(_verify_mcp_access_token("nope")) is None


# --- Single enforcement locus ---


class TestSingleExpiryEnforcementLocus:
    def test_auth_helper_has_no_local_expiry_check(self):
        """auth.py must not re-implement the expiry comparison — the
        provider's load_access_token is the only place it happens."""
        from reasons_service import auth

        source = inspect.getsource(auth._verify_mcp_access_token)
        assert "expires_at" not in source
        assert "time.time()" not in source

    def test_provider_load_access_token_enforces_expiry(self):
        """The provider's load_access_token must contain the expiry check."""
        source = inspect.getsource(ReasonsOAuthProvider.load_access_token)
        assert "expires_at" in source
        assert "time.time()" in source


def test_expired_token_rejected_across_both_paths():
    """The same expired token is rejected by both the /mcp middleware entry
    point (provider.load_access_token) and the /api/* helper."""
    provider = _provider()
    rows = {"tok-1": _row(expires_at=int(time.time()) - 10)}

    async def _check():
        # /mcp path (SDK middleware calls load_access_token)
        assert await provider.load_access_token("tok-1") is None
        # /api/* path
        with patch("reasons_service.mcp._provider", provider):
            assert await _verify_mcp_access_token("tok-1") is None

    with _patch_session_with_rows(rows):
        asyncio.run(_check())
