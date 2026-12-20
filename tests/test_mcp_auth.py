"""Tests for ReasonsOAuthProvider token loading (issue #183).

`load_access_token` must not return expired tokens — it now checks the
persisted `expires_at` and treats a missing `expires_at` as expired.
"""

import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from reasons_service.mcp_auth import ReasonsOAuthProvider


def _row(expires_at):
    row = MagicMock()
    row.token = "tok"
    row.client_id = "client-1"
    row.scopes = ["reasons:read"]
    row.expires_at = expires_at
    row.resource = None
    row.subject = "alice@example.com"
    return row


def _session(row):
    session = AsyncMock()
    session.get = AsyncMock(return_value=row)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=session)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


@pytest.fixture
def provider():
    return ReasonsOAuthProvider("gid", "gsecret", "http://cb")


class TestLoadAccessToken:
    @pytest.mark.asyncio
    async def test_valid_token_is_returned(self, provider):
        row = _row(int(time.time()) + 3600)
        with patch("reasons_service.mcp_auth.async_session", return_value=_session(row)):
            access = await provider.load_access_token("tok")
        assert access is not None
        assert access.subject == "alice@example.com"
        assert access.expires_at == row.expires_at

    @pytest.mark.asyncio
    async def test_expired_token_is_rejected(self, provider):
        row = _row(int(time.time()) - 10)
        with patch("reasons_service.mcp_auth.async_session", return_value=_session(row)):
            assert await provider.load_access_token("tok") is None

    @pytest.mark.asyncio
    async def test_token_expiring_now_is_rejected(self, provider):
        """A token whose expires_at equals the current time is expired."""
        row = _row(int(time.time()))
        with patch("reasons_service.mcp_auth.async_session", return_value=_session(row)):
            assert await provider.load_access_token("tok") is None

    @pytest.mark.asyncio
    async def test_missing_expires_at_is_rejected(self, provider):
        """A token with no expires_at must not be treated as non-expiring."""
        row = _row(None)
        with patch("reasons_service.mcp_auth.async_session", return_value=_session(row)):
            assert await provider.load_access_token("tok") is None

    @pytest.mark.asyncio
    async def test_unknown_token_is_rejected(self, provider):
        with patch("reasons_service.mcp_auth.async_session", return_value=_session(None)):
            assert await provider.load_access_token("tok") is None
