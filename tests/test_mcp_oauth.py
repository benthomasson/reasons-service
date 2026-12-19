"""Tests for the MCP OAuth provider boundary.

These tests exercise `ReasonsOAuthProvider` (the OAuth 2.1 authorization server
backing the /mcp endpoint) directly at the provider boundary: the /authorize
redirect to Google, authorization-code loading (including `code_challenge` and
expiry), `redirect_uri` validation, scope validation, and the persistence and
loading of access tokens via `McpAccessToken` rows.
"""

import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from mcp.server.auth.provider import (
    AccessToken,
    AuthorizationCode,
    AuthorizationParams,
    RefreshToken,
    TokenError,
)
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull, OAuthToken
from pydantic import AnyUrl

from reasons_service.db.models import McpAccessToken, McpClient, McpRefreshToken
from reasons_service.mcp_auth import (
    VALID_SCOPES,
    _OpenClient,
    _client_from_row,
    ReasonsOAuthProvider,
)

CALLBACK_URL = "https://reasons.example.com/mcp/oauth/callback"
REDIRECT_URI = "https://mcp-client.example.com/callback"


def make_provider() -> ReasonsOAuthProvider:
    return ReasonsOAuthProvider(
        google_client_id="google-client-id",
        google_client_secret="google-client-secret",
        callback_url=CALLBACK_URL,
    )


def make_client(client_id: str = "test-client", is_open: bool = False) -> OAuthClientInformationFull:
    """Build a registered (closed) or open OAuth client, as the provider stores them."""
    cls = _OpenClient if is_open else OAuthClientInformationFull
    return cls(
        client_id=client_id,
        redirect_uris=[REDIRECT_URI],
        token_endpoint_auth_method="none",
    )


def make_params(**overrides) -> AuthorizationParams:
    defaults = dict(
        client_id="test-client",
        redirect_uri=AnyUrl(REDIRECT_URI),
        redirect_uri_provided_explicitly=True,
        state="client-state-123",
        scopes=["reasons:read", "reasons:propose"],
        code_challenge="sOmeCh4llengeVerifierHash",
    )
    defaults.update(overrides)
    return AuthorizationParams(**defaults)


def make_code(**overrides) -> AuthorizationCode:
    defaults = dict(
        code="auth-code-abc",
        client_id="test-client",
        expires_at=int(time.time()) + 600,
        scopes=["reasons:read"],
        redirect_uri=AnyUrl(REDIRECT_URI),
        redirect_uri_provided_explicitly=True,
        code_challenge="sOmeCh4llengeVerifierHash",
        subject="alice@example.com",
    )
    defaults.update(overrides)
    return AuthorizationCode(**defaults)


class _FakeSession:
    """Async context manager that records objects added to the session."""

    def __init__(self, get_result=None):
        self._get_result = get_result
        self.added = []
        self.get_calls = []
        self.execute_calls = []
        self.commit = AsyncMock()
        self.add = MagicMock(side_effect=self.added.append)

    async def get(self, entity, key):
        self.get_calls.append((entity, key))
        return self._get_result

    async def execute(self, statement):
        self.execute_calls.append(statement)
        return MagicMock()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def make_session_factory(sessions):
    """Return an async_session replacement yielding the given sessions in order."""
    def factory():
        return sessions.pop(0)

    return factory


# --- /authorize: redirect to Google with a bound state ---


class TestAuthorize:
    """provider.authorize() is the /authorize handler's provider boundary."""

    @pytest.mark.asyncio
    async def test_authorize_returns_google_url_with_state(self):
        provider = make_provider()
        client = make_client()
        params = make_params()

        url = await provider.authorize(client, params)

        assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
        assert "client_id=google-client-id" in url
        assert "redirect_uri=" in url
        assert CALLBACK_URL in url or CALLBACK_URL.replace(":", "%3A").replace("/", "%2F") in url
        assert "response_type=code" in url
        assert "state=" in url
        assert "access_type=offline" in url

    @pytest.mark.asyncio
    async def test_authorize_records_pending_auth_bound_to_client_and_params(self):
        provider = make_provider()
        client = make_client()
        params = make_params()

        url = await provider.authorize(client, params)

        assert len(provider._pending_auth) == 1
        state = next(iter(provider._pending_auth))
        assert f"state={state}" in url
        pending = provider._pending_auth[state]
        assert pending["client_id"] == client.client_id
        assert pending["params"] is params

    @pytest.mark.asyncio
    async def test_authorize_states_are_unique_per_request(self):
        provider = make_provider()
        client = make_client()

        await provider.authorize(client, make_params(state="one"))
        await provider.authorize(client, make_params(state="two"))

        assert len(provider._pending_auth) == 2


# --- Authorization code loading (client binding, expiry, code_challenge) ---


class TestLoadAuthorizationCode:
    @pytest.mark.asyncio
    async def test_load_authorization_code_returns_code_for_matching_client(self):
        provider = make_provider()
        client = make_client()
        code = make_code()
        provider._auth_codes[code.code] = code

        loaded = await provider.load_authorization_code(client, code.code)
        assert loaded is code

    @pytest.mark.asyncio
    async def test_load_authorization_code_rejects_other_clients_code(self):
        """A code issued to one client must not be redeemed by another."""
        provider = make_provider()
        client = make_client()
        code = make_code(client_id="other-client")
        provider._auth_codes[code.code] = code

        assert await provider.load_authorization_code(client, code.code) is None

    @pytest.mark.asyncio
    async def test_load_authorization_code_rejects_expired_code(self):
        provider = make_provider()
        client = make_client()
        code = make_code(expires_at=int(time.time()) - 1)
        provider._auth_codes[code.code] = code

        assert await provider.load_authorization_code(client, code.code) is None

    @pytest.mark.asyncio
    async def test_load_authorization_code_returns_none_for_unknown_code(self):
        provider = make_provider()
        client = make_client()

        assert await provider.load_authorization_code(client, "no-such-code") is None

    @pytest.mark.asyncio
    async def test_load_authorization_code_preserves_code_challenge(self):
        """The PKCE code_challenge must survive the Google round-trip."""
        provider = make_provider()
        client = make_client()
        code = make_code(code_challenge="pkce-challenge-xyz")
        provider._auth_codes[code.code] = code

        loaded = await provider.load_authorization_code(client, code.code)
        assert loaded.code_challenge == "pkce-challenge-xyz"
        assert loaded.redirect_uri == AnyUrl(REDIRECT_URI)
        assert loaded.redirect_uri_provided_explicitly is True
        assert loaded.subject == "alice@example.com"


# --- redirect_uri validation ---


class TestRedirectUriValidation:
    def test_open_client_accepts_any_redirect_uri(self):
        """Auto-registered (open) clients may use redirect URIs unknown at registration."""
        client = _OpenClient(
            client_id="auto-registered",
            redirect_uris=["https://placeholder.invalid/callback"],
            token_endpoint_auth_method="none",
        )
        uri = client.validate_redirect_uri(AnyUrl("https://unknown-host.example.com/cb"))
        assert uri == AnyUrl("https://unknown-host.example.com/cb")

    def test_open_client_defaults_to_single_registered_uri(self):
        client = _OpenClient(
            client_id="auto-registered",
            redirect_uris=["https://placeholder.invalid/callback"],
            token_endpoint_auth_method="none",
        )
        assert client.validate_redirect_uri(None) == AnyUrl("https://placeholder.invalid/callback")

    def test_open_client_requires_explicit_uri_when_ambiguous(self):
        client = _OpenClient(
            client_id="auto-registered",
            redirect_uris=["https://one.example.com/cb", "https://two.example.com/cb"],
            token_endpoint_auth_method="none",
        )
        with pytest.raises(InvalidRedirectUriError):
            client.validate_redirect_uri(None)

    def test_closed_client_rejects_unregistered_redirect_uri(self):
        client = make_client()  # registered for REDIRECT_URI only
        with pytest.raises(InvalidRedirectUriError):
            client.validate_redirect_uri(AnyUrl("https://evil.example.com/cb"))

    def test_client_from_row_uses_open_class_only_for_open_rows(self):
        closed_row = McpClient(
            client_id="closed",
            client_data=make_client("closed").model_dump(mode="json"),
            is_open=False,
        )
        loaded = _client_from_row(closed_row)
        assert not isinstance(loaded, _OpenClient)

        open_row = McpClient(
            client_id="open",
            client_data=make_client("open", is_open=True).model_dump(mode="json"),
            is_open=True,
        )
        loaded_open = _client_from_row(open_row)
        assert isinstance(loaded_open, _OpenClient)
        # and the open client accepts the row's redirect URI
        assert loaded_open.validate_redirect_uri(AnyUrl(REDIRECT_URI)) == AnyUrl(REDIRECT_URI)


# --- Scope validation ---


class TestScopeValidation:
    def test_valid_scopes_pass_through_sorted_and_deduped(self):
        assert ReasonsOAuthProvider._validate_scopes(
            ["reasons:propose", "reasons:read", "reasons:propose"]
        ) == ["reasons:read", "reasons:propose"]

    def test_empty_scopes_return_empty(self):
        assert ReasonsOAuthProvider._validate_scopes([]) == []

    def test_invalid_scope_raises_invalid_scope(self):
        with pytest.raises(TokenError) as exc:
            ReasonsOAuthProvider._validate_scopes(["reasons:read", "admin:everything"])
        assert exc.value.error == "invalid_scope"
        assert "admin:everything" in exc.value.error_description

    def test_all_valid_scopes_accepted(self):
        assert ReasonsOAuthProvider._validate_scopes(sorted(VALID_SCOPES)) == sorted(VALID_SCOPES)


# --- Authorization code exchange (token issuance boundary) ---


class TestExchangeAuthorizationCode:
    @pytest.mark.asyncio
    async def test_exchange_persists_access_and_refresh_token_rows(self):
        provider = make_provider()
        client = make_client()
        code = make_code(scopes=["reasons:read"], subject="alice@example.com")

        session = _FakeSession()
        with patch("reasons_service.mcp_auth.async_session", make_session_factory([session])):
            token = await provider.exchange_authorization_code(client, code)

        assert isinstance(token, OAuthToken)
        assert token.token_type == "Bearer"
        assert token.access_token
        assert token.refresh_token
        assert token.expires_in == 86400

        assert [type(obj) for obj in session.added] == [McpAccessToken, McpRefreshToken]
        access_row, refresh_row = session.added

        assert access_row.token == token.access_token
        assert access_row.client_id == client.client_id
        assert access_row.scopes == ["reasons:read"]
        assert access_row.subject == "alice@example.com"
        assert access_row.expires_at > int(time.time())
        assert access_row.resource == code.resource

        assert refresh_row.token == token.refresh_token
        assert refresh_row.client_id == client.client_id
        assert refresh_row.scopes == ["reasons:read"]
        assert refresh_row.subject == "alice@example.com"
        session.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_exchange_consumes_authorization_code(self):
        provider = make_provider()
        client = make_client()
        code = make_code()
        provider._auth_codes[code.code] = code

        session = _FakeSession()
        with patch("reasons_service.mcp_auth.async_session", make_session_factory([session])):
            await provider.exchange_authorization_code(client, code)

        assert code.code not in provider._auth_codes

    @pytest.mark.asyncio
    async def test_exchange_rejects_invalid_scope(self):
        provider = make_provider()
        client = make_client()
        code = make_code(scopes=["reasons:read", "admin:everything"])

        with pytest.raises(TokenError) as exc:
            await provider.exchange_authorization_code(client, code)
        assert exc.value.error == "invalid_scope"


# --- Access token loading from McpAccessToken rows ---


class TestLoadAccessToken:
    @pytest.mark.asyncio
    async def test_load_access_token_builds_token_from_row(self):
        provider = make_provider()
        row = McpAccessToken(
            token="db-token-123",
            client_id="test-client",
            scopes=["reasons:read", "reasons:review"],
            expires_at=int(time.time()) + 3600,
            resource="https://reasons.example.com/mcp",
            subject="alice@example.com",
        )
        session = _FakeSession(get_result=row)

        with patch("reasons_service.mcp_auth.async_session", make_session_factory([session])):
            access = await provider.load_access_token("db-token-123")

        assert isinstance(access, AccessToken)
        assert access.token == "db-token-123"
        assert access.client_id == "test-client"
        assert access.scopes == ["reasons:read", "reasons:review"]
        assert access.expires_at == row.expires_at
        assert access.resource == "https://reasons.example.com/mcp"
        assert access.subject == "alice@example.com"
        # the lookup went through the McpAccessToken table
        assert session.get_calls == [(McpAccessToken, "db-token-123")]

    @pytest.mark.asyncio
    async def test_load_access_token_returns_none_for_unknown_token(self):
        provider = make_provider()
        session = _FakeSession(get_result=None)

        with patch("reasons_service.mcp_auth.async_session", make_session_factory([session])):
            assert await provider.load_access_token("no-such-token") is None

    @pytest.mark.asyncio
    async def test_load_access_token_handles_null_scopes(self):
        provider = make_provider()
        row = McpAccessToken(
            token="db-token-null-scopes",
            client_id="test-client",
            scopes=None,
            expires_at=int(time.time()) + 3600,
        )
        session = _FakeSession(get_result=row)

        with patch("reasons_service.mcp_auth.async_session", make_session_factory([session])):
            access = await provider.load_access_token("db-token-null-scopes")

        assert access.scopes == []


# --- Refresh token boundary ---


class TestRefreshToken:
    @pytest.mark.asyncio
    async def test_load_refresh_token_requires_matching_client(self):
        provider = make_provider()
        client = make_client()
        row = McpRefreshToken(
            token="refresh-123",
            client_id="other-client",
            scopes=["reasons:read"],
            subject="alice@example.com",
        )
        session = _FakeSession(get_result=row)

        with patch("reasons_service.mcp_auth.async_session", make_session_factory([session])):
            assert await provider.load_refresh_token(client, "refresh-123") is None

    @pytest.mark.asyncio
    async def test_load_refresh_token_returns_token_for_matching_client(self):
        provider = make_provider()
        client = make_client()
        row = McpRefreshToken(
            token="refresh-123",
            client_id=client.client_id,
            scopes=["reasons:read"],
            subject="alice@example.com",
        )
        session = _FakeSession(get_result=row)

        with patch("reasons_service.mcp_auth.async_session", make_session_factory([session])):
            refresh = await provider.load_refresh_token(client, "refresh-123")

        assert isinstance(refresh, RefreshToken)
        assert refresh.token == "refresh-123"
        assert refresh.client_id == client.client_id
        assert refresh.scopes == ["reasons:read"]
        assert refresh.subject == "alice@example.com"

    @pytest.mark.asyncio
    async def test_refresh_rejects_scope_escalation(self):
        provider = make_provider()
        client = make_client()
        refresh = RefreshToken(
            token="refresh-123",
            client_id=client.client_id,
            scopes=["reasons:read"],
            expires_at=int(time.time()) + 86400,
            subject="alice@example.com",
        )

        with pytest.raises(TokenError) as exc:
            await provider.exchange_refresh_token(
                client, refresh, ["reasons:read", "reasons:review"]
            )
        assert exc.value.error == "invalid_scope"
        assert "reasons:review" in exc.value.error_description

    @pytest.mark.asyncio
    async def test_refresh_rotates_tokens_and_preserves_subject(self):
        provider = make_provider()
        client = make_client()
        refresh = RefreshToken(
            token="refresh-123",
            client_id=client.client_id,
            scopes=["reasons:read"],
            expires_at=int(time.time()) + 86400,
            subject="alice@example.com",
        )
        session = _FakeSession()

        with patch("reasons_service.mcp_auth.async_session", make_session_factory([session])):
            token = await provider.exchange_refresh_token(client, refresh, [])

        assert token.access_token != refresh.token
        assert token.refresh_token != refresh.token
        assert [type(obj) for obj in session.added] == [McpAccessToken, McpRefreshToken]
        access_row, refresh_row = session.added
        assert access_row.subject == "alice@example.com"
        assert access_row.scopes == ["reasons:read"]
        assert refresh_row.subject == "alice@example.com"
        # old tokens are revoked by the two DELETE statements issued before insert
        assert len(session.execute_calls) == 2
        session.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_revoke_token_deletes_access_token_row(self):
        provider = make_provider()
        access = AccessToken(
            token="access-123",
            client_id="test-client",
            scopes=["reasons:read"],
            expires_at=int(time.time()) + 3600,
        )
        session = _FakeSession()

        with patch("reasons_service.mcp_auth.async_session", make_session_factory([session])):
            await provider.revoke_token(access)

        assert len(session.execute_calls) == 1
        session.commit.assert_awaited_once()


# --- Client registration boundary ---


class TestClientRegistration:
    @pytest.mark.asyncio
    async def test_get_client_auto_registers_unknown_client_as_open(self):
        provider = make_provider()
        lookup_session = _FakeSession(get_result=None)
        write_session = _FakeSession()

        with patch(
            "reasons_service.mcp_auth.async_session",
            make_session_factory([lookup_session, write_session]),
        ):
            client = await provider.get_client("brand-new-client")

        assert isinstance(client, _OpenClient)
        assert client.client_id == "brand-new-client"
        # first session performed the lookup that found nothing
        assert lookup_session.get_calls == [(McpClient, "brand-new-client")]
        # second session persisted the auto-registered client
        assert len(write_session.added) == 1
        row = write_session.added[0]
        assert isinstance(row, McpClient)
        assert row.client_id == "brand-new-client"
        assert row.is_open is True
        write_session.commit.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_get_client_returns_existing_closed_client(self):
        provider = make_provider()
        existing = make_client("known-client")
        row = McpClient(
            client_id="known-client",
            client_data=existing.model_dump(mode="json"),
            is_open=False,
        )
        session = _FakeSession(get_result=row)

        with patch("reasons_service.mcp_auth.async_session", make_session_factory([session])):
            client = await provider.get_client("known-client")

        assert not isinstance(client, _OpenClient)
        assert client.client_id == "known-client"
        assert client.validate_redirect_uri(AnyUrl(REDIRECT_URI)) == AnyUrl(REDIRECT_URI)

    @pytest.mark.asyncio
    async def test_register_client_persists_client_data(self):
        provider = make_provider()
        client = make_client("registered-client")
        session = _FakeSession(get_result=None)

        with patch("reasons_service.mcp_auth.async_session", make_session_factory([session])):
            await provider.register_client(client)

        assert len(session.added) == 1
        row = session.added[0]
        assert row.client_id == "registered-client"
        assert row.client_data == client.model_dump(mode="json")
        assert row.is_open is False
        session.commit.assert_awaited_once()
