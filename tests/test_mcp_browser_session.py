"""Tests for MCP OAuth browser session binding (issue #205).

The `_pending_auth` entry created by `ReasonsOAuthProvider.authorize` must
record a browser session/cookie identifier so the Google callback can verify
that the browser redeeming the state is the one that started the flow.
"""

import time
from unittest.mock import MagicMock

from mcp.server.auth.provider import AuthorizationParams
from pydantic import AnyUrl

from reasons_service.mcp_auth import (
    BROWSER_SESSION_COOKIE,
    BROWSER_SESSION_TTL,
    ReasonsOAuthProvider,
)


def _make_provider() -> ReasonsOAuthProvider:
    return ReasonsOAuthProvider(
        google_client_id="google-id",
        google_client_secret="google-secret",
        callback_url="https://example.com/mcp/oauth/callback",
    )


def _make_params() -> AuthorizationParams:
    return AuthorizationParams(
        state="client-state",
        scopes=["reasons:read"],
        code_challenge="E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM",
        redirect_uri=AnyUrl("http://localhost:6274/oauth/callback"),
        redirect_uri_provided_explicitly=False,
        resource=None,
    )


class _FakeClient:
    client_id = "test-client"


def _start_flow(provider: ReasonsOAuthProvider, browser_session_id=None) -> str:
    """Call authorize() and return the generated state key."""
    import asyncio

    url = asyncio.run(
        provider.authorize(_FakeClient(), _make_params(), browser_session_id)
    )
    assert "accounts.google.com" in url
    (state,) = provider._pending_auth.keys()
    return state


# --- authorize records a browser session identifier ---


class TestAuthorizeRecordsBrowserSession:
    def test_pending_auth_contains_browser_session_id(self):
        provider = _make_provider()
        state = _start_flow(provider, browser_session_id="browser-abc")

        entry = provider._pending_auth[state]
        assert "browser_session_id" in entry
        assert entry["browser_session_id"] is not None

    def test_browser_session_id_is_hashed_not_stored_raw(self):
        provider = _make_provider()
        state = _start_flow(provider, browser_session_id="browser-abc")

        # Only a keyed hash of the cookie value is kept server-side.
        assert provider._pending_auth[state]["browser_session_id"] == (
            provider.browser_session_cookie_value("browser-abc")
        )
        assert "browser-abc" not in str(provider._pending_auth[state])

    def test_pending_auth_records_expiry(self):
        provider = _make_provider()
        before = time.time()
        state = _start_flow(provider, browser_session_id="browser-abc")

        expires_at = provider._pending_auth[state]["browser_session_expires_at"]
        assert expires_at == before + BROWSER_SESSION_TTL or expires_at > before

    def test_authorize_without_cookie_leaves_binding_absent(self):
        provider = _make_provider()
        state = _start_flow(provider)

        entry = provider._pending_auth[state]
        assert entry["browser_session_id"] is None
        assert entry["params"] is not None
        assert entry["client_id"] == "test-client"


# --- verify_browser_session ---


class TestVerifyBrowserSession:
    def test_matching_session_verifies(self):
        provider = _make_provider()
        state = _start_flow(provider, browser_session_id="browser-abc")
        assert provider.verify_browser_session(state, "browser-abc") is True

    def test_different_session_is_rejected(self):
        provider = _make_provider()
        state = _start_flow(provider, browser_session_id="browser-abc")
        assert provider.verify_browser_session(state, "attacker-session") is False

    def test_missing_cookie_is_rejected(self):
        provider = _make_provider()
        state = _start_flow(provider, browser_session_id="browser-abc")
        assert provider.verify_browser_session(state, None) is False

    def test_unbound_entry_is_rejected(self):
        # A flow started without a cookie has nothing to compare against.
        provider = _make_provider()
        state = _start_flow(provider)
        assert provider.verify_browser_session(state, "browser-abc") is False

    def test_unknown_state_is_rejected(self):
        provider = _make_provider()
        _start_flow(provider, browser_session_id="browser-abc")
        assert provider.verify_browser_session("unknown-state", "browser-abc") is False

    def test_expired_entry_is_rejected_and_removed(self):
        provider = _make_provider()
        state = _start_flow(provider, browser_session_id="browser-abc")
        provider._pending_auth[state]["browser_session_expires_at"] = time.time() - 1

        assert provider.verify_browser_session(state, "browser-abc") is False
        assert state not in provider._pending_auth

    def test_verify_with_explicit_pending_entry(self):
        """The callback pops the entry before verifying, so the entry can be passed in."""
        provider = _make_provider()
        state = _start_flow(provider, browser_session_id="browser-abc")
        pending = provider._pending_auth.pop(state)

        assert provider.verify_browser_session(state, "browser-abc", pending) is True
        assert provider.verify_browser_session(state, "attacker", pending) is False


# --- cookie helpers ---


class TestBrowserSessionCookieHelpers:
    def test_get_browser_session_id_reads_cookie(self):
        provider = _make_provider()
        request = MagicMock()
        request.cookies = {BROWSER_SESSION_COOKIE: "browser-abc"}

        assert provider.get_browser_session_id(request) == "browser-abc"

    def test_get_browser_session_id_missing_cookie(self):
        provider = _make_provider()
        request = MagicMock()
        request.cookies = {}

        assert provider.get_browser_session_id(request) is None

    def test_ensure_browser_session_id_returns_existing(self):
        provider = _make_provider()
        request = MagicMock()
        request.cookies = {BROWSER_SESSION_COOKIE: "browser-abc"}

        assert provider.ensure_browser_session_id(request) == "browser-abc"

    def test_ensure_browser_session_id_mints_new_value(self):
        provider = _make_provider()
        request = MagicMock()
        request.cookies = {}

        minted = provider.ensure_browser_session_id(request)
        assert minted
        assert len(minted) >= 32

    def test_hash_depends_on_secret_key(self):
        provider = _make_provider()
        value = provider.browser_session_cookie_value("browser-abc")
        assert value == provider.browser_session_cookie_value("browser-abc")

        from unittest.mock import patch

        with patch("reasons_service.mcp_auth.settings") as mock_settings:
            mock_settings.secret_key = "a-different-secret"
            assert provider.browser_session_cookie_value("browser-abc") != value
