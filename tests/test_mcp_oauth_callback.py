"""Tests for the MCP Google OAuth callback ID token verification (issue #210).

The callback must verify the Google ID token's signature (via Google's
tokeninfo endpoint) rather than decoding the JWT payload locally.
"""

import base64
import json
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def _b64(obj: dict) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")


def _forged_id_token(email: str = "attacker@example.com") -> str:
    """A JWT-shaped token claiming `email` that Google never signed."""
    header = _b64({"alg": "RS256", "kid": "fake"})
    payload = _b64(
        {
            "iss": "https://accounts.google.com",
            "aud": "test-client-id",
            "email": email,
            "email_verified": True,
            "exp": int(time.time()) + 3600,
        }
    )
    return f"{header}.{payload}.fake-signature"


@pytest.fixture
def mcp_module(monkeypatch, tmp_path):
    """Import reasons_service.mcp with Google OAuth enabled and a SQLite DB.

    `reasons_service.mcp` only registers the /oauth/callback route (and the
    auth provider) when GOOGLE_CLIENT_ID/SECRET are set at import time, so
    the module is re-imported in a clean subprocess-like environment.
    """
    import importlib
    import sys

    db_path = tmp_path / "reasons.db"
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "test-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "test-client-secret")
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
    monkeypatch.setenv("DATABASE_URL_SYNC", f"sqlite:///{db_path}")
    monkeypatch.setenv("REASONS_PUBLIC_REGISTRATION", "true")

    for name in [n for n in sys.modules if n.startswith("reasons_service")]:
        del sys.modules[name]

    import reasons_service.config as config
    importlib.reload(config)
    from reasons_service.db.connection import init_db
    init_db()

    import reasons_service.mcp as m
    return m


@pytest.fixture
def callback_client(mcp_module):
    from starlette.testclient import TestClient

    app = mcp_module.mcp.streamable_http_app()
    return TestClient(app)


def _seed_pending_auth(m, state: str = "pending-state") -> None:
    from mcp.server.auth.provider import AuthorizationParams

    m._provider._pending_auth[state] = {
        "params": AuthorizationParams(
            state="mcp-client-state",
            scopes=["reasons:read"],
            code_challenge="",
            redirect_uri="https://mcp-client.example/callback",
            redirect_uri_provided_explicitly=True,
            resource=None,
        ),
        "client_id": "mcp-client",
    }


def _mock_token_exchange(id_token: str) -> MagicMock:
    """A successful Google token exchange response carrying `id_token`."""
    resp = MagicMock()
    resp.status_code = 200
    resp.json = lambda: {"access_token": "google-access-token", "id_token": id_token}
    return resp


class TestGoogleOauthCallbackIdTokenVerification:
    def test_forged_id_token_is_rejected(self, mcp_module, callback_client):
        """An unsigned/tampered ID token must not yield an MCP auth code.

        Regression test for issue #210: the callback previously base64-decoded
        the payload without verifying the signature, so a forged token could
        impersonate any user email.
        """
        m = mcp_module
        _seed_pending_auth(m)

        with patch.object(m.httpx, "AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            mock_client.post.return_value = _mock_token_exchange(_forged_id_token())

            resp = callback_client.get(
                "/oauth/callback", params={"code": "google-code", "state": "pending-state"}
            )

        assert resp.status_code == 502
        assert "verify" in resp.text.lower()
        # No MCP authorization code may be minted from a forged token
        assert m._provider._auth_codes == {}

    def test_verification_uses_google_tokeninfo_not_local_decode(self, mcp_module, callback_client):
        """The callback must delegate to `_verify_google_id_token` (signature check)."""
        m = mcp_module
        _seed_pending_auth(m)

        with (
            patch.object(
                m.httpx, "AsyncClient"
            ) as mock_client_cls,
            patch(
                "reasons_service.auth._verify_google_id_token",
                new=AsyncMock(return_value=None),
            ) as mock_verify,
        ):
            mock_client = AsyncMock()
            mock_client_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            mock_client.post.return_value = _mock_token_exchange(_forged_id_token())

            resp = callback_client.get(
                "/oauth/callback", params={"code": "google-code", "state": "pending-state"}
            )

        mock_verify.assert_awaited_once_with(_forged_id_token())
        assert resp.status_code == 502

    def test_verified_id_token_mints_authorization_code(self, mcp_module, callback_client):
        """A token that passes Google verification completes the flow."""
        m = mcp_module
        _seed_pending_auth(m, "pending-state-2")

        with (
            patch.object(
                m.httpx, "AsyncClient"
            ) as mock_client_cls,
            patch(
                "reasons_service.auth._verify_google_id_token",
                new=AsyncMock(return_value="alice@example.com"),
            ),
        ):
            mock_client = AsyncMock()
            mock_client_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            mock_client.post.return_value = _mock_token_exchange(_forged_id_token("alice@example.com"))

            resp = callback_client.get(
                "/oauth/callback",
                params={"code": "google-code", "state": "pending-state-2"},
                follow_redirects=False,
            )

        assert resp.status_code == 302
        location = resp.headers["location"]
        assert location.startswith("https://mcp-client.example/callback")
        assert "state=mcp-client-state" in location
        assert len(m._provider._auth_codes) == 1
        (code,) = m._provider._auth_codes.values()
        assert code.subject == "alice@example.com"
        assert code.client_id == "mcp-client"

    def test_missing_id_token_is_rejected(self, mcp_module, callback_client):
        """No ID token in the Google response — the callback must fail closed."""
        m = mcp_module
        _seed_pending_auth(m, "pending-state-3")

        with patch.object(m.httpx, "AsyncClient") as mock_client_cls:
            mock_client = AsyncMock()
            mock_client_cls.return_value.__aenter__ = AsyncMock(return_value=mock_client)
            mock_client_cls.return_value.__aexit__ = AsyncMock(return_value=False)
            mock_client.post.return_value = _mock_token_exchange("")

            resp = callback_client.get(
                "/oauth/callback", params={"code": "google-code", "state": "pending-state-3"}
            )

        assert resp.status_code == 502
        assert m._provider._auth_codes == {}
