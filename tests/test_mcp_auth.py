"""Tests for MCP OAuth provider authorization-code lifecycle (issue #234).

Abandoned or expired authorization codes must be removed from the in-memory
``_auth_codes`` store by a path other than ``exchange_authorization_code`` —
previously that was the only place codes were ever deleted, so any code that
was issued but never redeemed accumulated forever.
"""

import asyncio
import time
from unittest.mock import AsyncMock, MagicMock, patch

from mcp.server.auth.provider import AuthorizationCode, AuthorizationParams
from mcp.shared.auth import OAuthClientInformationFull

from reasons_service.mcp_auth import ReasonsOAuthProvider


def _make_provider() -> ReasonsOAuthProvider:
    return ReasonsOAuthProvider(
        google_client_id="google-client-id",
        google_client_secret="google-client-secret",
        callback_url="https://example.invalid/oauth/callback",
    )


def _make_client(client_id: str = "client-1") -> OAuthClientInformationFull:
    return OAuthClientInformationFull(
        client_id=client_id,
        redirect_uris=["https://client.invalid/callback"],
        token_endpoint_auth_method="none",
    )


def _make_code(
    code: str,
    client_id: str = "client-1",
    expires_at: float | None = None,
    scopes: list[str] | None = None,
) -> AuthorizationCode:
    return AuthorizationCode(
        code=code,
        scopes=scopes or [],
        expires_at=expires_at if expires_at is not None else time.time() + 600,
        client_id=client_id,
        code_challenge="s" * 43,
        redirect_uri="https://client.invalid/callback",
        redirect_uri_provided_explicitly=True,
        resource=None,
        subject="user@example.com",
    )


def _make_params(client_id: str = "client-1") -> AuthorizationParams:
    return AuthorizationParams(
        client_id=client_id,
        redirect_uri="https://client.invalid/callback",
        redirect_uri_provided_explicitly=True,
        state="state-123",
        scopes=["reasons:read"],
        code_challenge="s" * 43,
    )


# --- _prune_expired_auth_codes ---


class TestPruneExpiredAuthCodes:
    def test_prune_removes_expired_codes(self):
        provider = _make_provider()
        provider._auth_codes["expired"] = _make_code("expired", expires_at=time.time() - 1)
        provider._prune_expired_auth_codes()
        assert "expired" not in provider._auth_codes

    def test_prune_keeps_valid_codes(self):
        provider = _make_provider()
        provider._auth_codes["valid"] = _make_code("valid", expires_at=time.time() + 600)
        provider._prune_expired_auth_codes()
        assert "valid" in provider._auth_codes

    def test_prune_boundary_code_expiring_now_is_removed(self):
        """A code whose expires_at equals now is no longer valid (load uses `>`)."""
        provider = _make_provider()
        now = 1_000_000.0
        provider._auth_codes["boundary"] = _make_code("boundary", expires_at=now)
        provider._prune_expired_auth_codes(now=now)
        assert "boundary" not in provider._auth_codes

    def test_prune_empty_store_is_noop(self):
        provider = _make_provider()
        provider._prune_expired_auth_codes()
        assert provider._auth_codes == {}


# --- load_authorization_code ---


class TestLoadAuthorizationCode:
    def test_load_prunes_expired_code_from_store(self):
        """An expired code is deleted when looked up, not merely ignored."""
        provider = _make_provider()
        provider._auth_codes["stale"] = _make_code("stale", expires_at=time.time() - 10)
        client = _make_client()

        result = asyncio.run(provider.load_authorization_code(client, "stale"))

        assert result is None
        assert "stale" not in provider._auth_codes

    def test_load_prunes_expired_code_even_when_other_code_looked_up(self):
        """The sweep removes all expired entries, not just the requested one."""
        provider = _make_provider()
        provider._auth_codes["stale"] = _make_code("stale", expires_at=time.time() - 10)
        fresh = _make_code("fresh")
        provider._auth_codes["fresh"] = fresh
        client = _make_client()

        result = asyncio.run(provider.load_authorization_code(client, "fresh"))

        assert result is fresh
        assert "stale" not in provider._auth_codes
        assert "fresh" in provider._auth_codes

    def test_load_returns_valid_code_and_keeps_it(self):
        provider = _make_provider()
        code = _make_code("fresh")
        provider._auth_codes["fresh"] = code
        client = _make_client()

        result = asyncio.run(provider.load_authorization_code(client, "fresh"))

        assert result is code
        assert "fresh" in provider._auth_codes

    def test_load_returns_none_for_other_clients_code(self):
        provider = _make_provider()
        provider._auth_codes["other"] = _make_code("other", client_id="client-2")
        client = _make_client("client-1")

        result = asyncio.run(provider.load_authorization_code(client, "other"))

        assert result is None


# --- authorize ---


class TestAuthorizePrunesAbandonedCodes:
    def test_authorize_prunes_expired_codes(self):
        """Starting a new flow sweeps out codes abandoned by previous flows."""
        provider = _make_provider()
        provider._auth_codes["abandoned"] = _make_code("abandoned", expires_at=time.time() - 10)
        client = _make_client()

        url = asyncio.run(provider.authorize(client, _make_params()))

        assert url.startswith("https://accounts.google.com/")
        assert "abandoned" not in provider._auth_codes
        assert len(provider._pending_auth) == 1


# --- exchange_authorization_code ---


class TestExchangeAuthorizationCode:
    def _mock_session(self):
        mock_session = MagicMock()
        mock_session.add = MagicMock()
        mock_session.commit = AsyncMock()
        mock_ctx = MagicMock()
        mock_ctx.__aenter__ = AsyncMock(return_value=mock_session)
        mock_ctx.__aexit__ = AsyncMock(return_value=False)
        return mock_ctx, mock_session

    def test_exchange_consumes_the_code_and_prunes_others(self):
        provider = _make_provider()
        provider._auth_codes["abandoned"] = _make_code("abandoned", expires_at=time.time() - 10)
        target = _make_code("target", scopes=["reasons:read"])
        provider._auth_codes["target"] = target
        client = _make_client()
        mock_ctx, mock_session = self._mock_session()

        with patch("reasons_service.mcp_auth.async_session", return_value=mock_ctx):
            token = asyncio.run(provider.exchange_authorization_code(client, target))

        assert token.token_type == "Bearer"
        assert "target" not in provider._auth_codes
        assert "abandoned" not in provider._auth_codes
        assert mock_session.add.call_count == 2  # access token + refresh token
