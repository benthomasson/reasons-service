"""Test that MCP tools forward user identity to the REST API."""

import importlib
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.provider import AccessToken

from reasons_service.mcp import _headers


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


# --- Google OAuth callback: ID token verification ---
#
# The callback must verify the Google ID token (signature, audience, expiry)
# instead of base64-decoding the payload and trusting its claims directly.
# These tests load reasons_service.mcp with Google OAuth configured so the
# callback route exists, then exercise it with the token exchange and the
# verification helper mocked out.


@pytest.fixture()
def mcp_with_auth(monkeypatch):
    """Import reasons_service.mcp as if Google OAuth were configured."""
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setenv("DATABASE_URL", "sqlite+aiosqlite://")
    monkeypatch.setenv("DATABASE_URL_SYNC", "sqlite://")
    monkeypatch.setattr(sys, "modules", {name: mod for name, mod in sys.modules.items()
                                         if name != "reasons_service.mcp"})
    mcp_mod = importlib.import_module("reasons_service.mcp")
    # The module may already be in sys.modules under its real name; drop it so
    # the next import re-executes it with auth enabled.
    import reasons_service.mcp as loaded
    assert loaded._provider is not None
    yield loaded
    # Reload once more (without env vars necessarily set) so subsequent
    # imports in the same process see a consistent state.
    importlib.reload(loaded)


class _FakeQueryParams(dict):
    def get(self, key, default=None):
        return super().get(key, default)


class _FakeRequest:
    def __init__(self, params: dict):
        self.query_params = _FakeQueryParams(params)


def _token_response(id_token: str) -> MagicMock:
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = {"id_token": id_token, "access_token": "google-access"}
    return resp


def _pending_auth():
    """A pending-auth entry shaped like the provider stores it."""
    params = MagicMock()
    params.scopes = ["reasons:read"]
    params.state = "mcp-state"
    params.code_challenge = None
    params.redirect_uri = "https://client.example/cb"
    params.redirect_uri_provided_explicitly = True
    params.resource = None
    return {"params": params, "client_id": "mcp-client-1"}


class TestCallbackVerifiesIdToken:
    @pytest.mark.asyncio
    async def test_valid_id_token_issues_mcp_code_with_verified_subject(self, mcp_with_auth):
        provider = mcp_with_auth._provider
        provider._pending_auth["state-123"] = _pending_auth()

        request = _FakeRequest({"code": "google-code", "state": "state-123"})

        with patch.object(mcp_with_auth.httpx, "AsyncClient") as client_cls, \
                patch("reasons_service.mcp._verify_google_id_token",
                      new=None) as _unused, \
                patch("reasons_service.auth._verify_google_id_token",
                      new=AsyncMock(return_value="Alice@Example.com ")):
            client = AsyncMock()
            client.post.return_value = _token_response("header.payload.sig")
            client_cls.return_value.__aenter__ = AsyncMock(return_value=client)
            client_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            # The helper is imported inside the callback from reasons_service.auth,
            # so patch it there after the module under test is loaded.
            response = await mcp_with_auth.google_oauth_callback(request)

        assert response.status_code == 302
        # One MCP authorization code was issued for the verified email
        assert len(provider._auth_codes) == 1
        code = next(iter(provider._auth_codes.values()))
        assert code.subject == "alice@example.com"
        # The redirect carries the code and echoes the MCP client's state
        assert "code=" in response.headers["location"]
        assert "state=mcp-state" in response.headers["location"]

    @pytest.mark.asyncio
    async def test_unverified_id_token_is_rejected(self, mcp_with_auth):
        provider = mcp_with_auth._provider
        provider._pending_auth["state-456"] = _pending_auth()

        request = _FakeRequest({"code": "google-code", "state": "state-456"})

        with patch.object(mcp_with_auth.httpx, "AsyncClient") as client_cls, \
                patch("reasons_service.auth._verify_google_id_token",
                      new=AsyncMock(return_value=None)):
            client = AsyncMock()
            client.post.return_value = _token_response("forged.payload.sig")
            client_cls.return_value.__aenter__ = AsyncMock(return_value=client)
            client_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            response = await mcp_with_auth.google_oauth_callback(request)

        assert response.status_code == 502
        assert "Invalid or unverified Google ID token" in response.body.decode()
        # No MCP authorization code may be issued from an unverified token
        assert provider._auth_codes == {}
