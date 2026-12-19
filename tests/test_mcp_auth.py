"""Tests for ReasonsOAuthProvider client lookup/registration in mcp_auth.py."""

from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull
from pydantic import AnyUrl

from reasons_service.mcp_auth import ReasonsOAuthProvider


def _make_provider() -> ReasonsOAuthProvider:
    return ReasonsOAuthProvider(
        google_client_id="google-client-id",
        google_client_secret="google-client-secret",
        callback_url="https://example.com/oauth/callback",
)


def _mock_session(row=None):
    """Session mock that returns `row` from session.get(McpClient, ...)."""
    session = AsyncMock()
    session.get = AsyncMock(return_value=row)
    session.add = MagicMock()
    session.commit = AsyncMock()
    return session


def _session_ctx(session):
    """Context manager usable as `async_session()` returning `session`."""
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=session)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


def _stored_client(client_id="known-client"):
    """A stored McpClient row equivalent to a normally-registered client."""
    client = OAuthClientInformationFull(
        client_id=client_id,
        client_name="Known Client",
        redirect_uris=["https://client.example.com/callback"],
        token_endpoint_auth_method="none",
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        scope="reasons:read",
    )
    return MagicMock(
        client_id=client_id,
        client_data=client.model_dump(mode="json"),
        is_open=False,
    )


class TestGetClient:
    """get_client must only look up stored clients — never create them."""

    @pytest.mark.asyncio
    async def test_unknown_client_id_returns_none(self):
        """Issue #160: an unknown client_id must not be auto-registered."""
        provider = _make_provider()
        session = _mock_session(row=None)

        with patch("reasons_service.mcp_auth.async_session", return_value=_session_ctx(session)):
            result = await provider.get_client("never-seen-client-id")

        assert result is None

    @pytest.mark.asyncio
    async def test_unknown_client_id_is_not_persisted(self):
        """No McpClient row may be created for an unknown client_id."""
        provider = _make_provider()
        session = _mock_session(row=None)

        with patch("reasons_service.mcp_auth.async_session", return_value=_session_ctx(session)):
            await provider.get_client("never-seen-client-id")

        session.add.assert_not_called()
        session.commit.assert_not_awaited()

    @pytest.mark.asyncio
    async def test_stored_client_is_returned(self):
        provider = _make_provider()
        stored = _stored_client()
        session = _mock_session(row=stored)

        with patch("reasons_service.mcp_auth.async_session", return_value=_session_ctx(session)):
            result = await provider.get_client("known-client")

        assert result is not None
        assert result.client_id == "known-client"
        assert "https://client.example.com/callback" in [str(u) for u in result.redirect_uris]

    @pytest.mark.asyncio
    async def test_stored_client_is_not_open(self):
        """A normally registered client must enforce its registered redirect URIs."""
        provider = _make_provider()
        stored = _stored_client()
        session = _mock_session(row=stored)

        with patch("reasons_service.mcp_auth.async_session", return_value=_session_ctx(session)):
            result = await provider.get_client("known-client")

        # Registered redirect URI is accepted, arbitrary ones are rejected.
        assert result.validate_redirect_uri(AnyUrl("https://client.example.com/callback"))
        with pytest.raises(InvalidRedirectUriError):
            result.validate_redirect_uri(AnyUrl("https://attacker.example.com/callback"))


class TestRegisterClient:
    """register_client is the only path that creates McpClient rows."""

    @pytest.mark.asyncio
    async def test_register_client_persists_new_client(self):
        provider = _make_provider()
        session = _mock_session(row=None)
        client = OAuthClientInformationFull(
            client_id="new-client",
            redirect_uris=["https://new.example.com/callback"],
            token_endpoint_auth_method="none",
        )

        with patch("reasons_service.mcp_auth.async_session", return_value=_session_ctx(session)):
            await provider.register_client(client)

        session.add.assert_called_once()
        added = session.add.call_args[0][0]
        assert added.client_id == "new-client"
        assert added.is_open is False
        session.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_registered_client_is_retrievable_via_get_client(self):
        """A client stored by register_client is returned by get_client."""
        provider = _make_provider()
        client = OAuthClientInformationFull(
            client_id="new-client",
            redirect_uris=["https://new.example.com/callback"],
            token_endpoint_auth_method="none",
        )

        # register_client path
        session = _mock_session(row=None)
        with patch("reasons_service.mcp_auth.async_session", return_value=_session_ctx(session)):
            await provider.register_client(client)
        stored = session.add.call_args[0][0]
        assert stored.client_id == "new-client"
        assert stored.is_open is False

        # get_client path, with the row register_client would have persisted
        session = _mock_session(row=stored)
        with patch("reasons_service.mcp_auth.async_session", return_value=_session_ctx(session)):
            result = await provider.get_client("new-client")

        assert result is not None
        assert result.client_id == "new-client"
