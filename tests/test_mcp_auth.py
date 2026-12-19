"""Tests for the MCP OAuth provider (reasons_service.mcp_auth).

Fail-closed authentication behavior:
- unknown client_ids are not auto-registered
- empty scope requests do not produce unscoped sessions
"""

import asyncio

import pytest
from mcp.server.auth.provider import AuthorizationCode
from mcp.shared.auth import OAuthClientInformationFull
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from reasons_service.db import models as db_models
from reasons_service.mcp_auth import ReasonsOAuthProvider, RefreshToken, TokenError


class TestDb:
    """Isolated SQLite database with its own event loop and session factory.

    All async work for a test runs on a single loop so SQLAlchemy connection
    pooling never crosses loops; the engine is disposed on close().
    """

    def __init__(self, tmp_path):
        self._loop = asyncio.new_event_loop()
        self._engine = self._loop.run_until_complete(self._create(tmp_path))
        self.session_factory = async_sessionmaker(self._engine, expire_on_commit=False)

    @staticmethod
    async def _create(tmp_path):
        engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/mcp_auth_test.db")
        async with engine.begin() as conn:
            await conn.run_sync(db_models.Base.metadata.create_all)
        return engine

    def run(self, coro):
        return self._loop.run_until_complete(coro)

    async def all_client_ids(self):
        async with self.session_factory() as session:
            rows = await session.execute(select(db_models.McpClient.client_id))
            return sorted(r[0] for r in rows.all())

    def close(self):
        self._loop.run_until_complete(self._engine.dispose())
        self._loop.close()


@pytest.fixture
def provider_db(tmp_path, monkeypatch):
    """A (provider, TestDb) pair; the provider uses the isolated database."""
    test_db = TestDb(tmp_path)
    monkeypatch.setattr("reasons_service.mcp_auth.async_session", test_db.session_factory)
    provider = ReasonsOAuthProvider("google-client-id", "google-client-secret", "http://callback")
    yield provider, test_db
    test_db.close()


def _client_info():
    return OAuthClientInformationFull(
        client_id="test-client",
        redirect_uris=["https://example.com/callback"],
        token_endpoint_auth_method="none",
    )


def _auth_code(code: str, scopes: list[str]) -> AuthorizationCode:
    return AuthorizationCode(
        code=code,
        scopes=scopes,
        expires_at=9999999999.0,
        client_id="test-client",
        code_challenge="challenge",
        redirect_uri="https://example.com/callback",
        redirect_uri_provided_explicitly=True,
        subject="user@example.com",
    )


def test_validate_scopes_rejects_empty_scope_list():
    """No unscoped sessions: an empty scope request must fail closed."""
    with pytest.raises(TokenError) as exc_info:
        ReasonsOAuthProvider._validate_scopes([])
    assert exc_info.value.error == "invalid_scope"


def test_validate_scopes_rejects_unknown_scopes():
    with pytest.raises(TokenError) as exc_info:
        ReasonsOAuthProvider._validate_scopes(["bogus:scope"])
    assert exc_info.value.error == "invalid_scope"


def test_validate_scopes_normalizes_valid_scopes():
    assert ReasonsOAuthProvider._validate_scopes(
        ["reasons:review", "reasons:read", "reasons:read"]
    ) == ["reasons:read", "reasons:review"]


def test_get_client_does_not_auto_register_unknown_client(provider_db):
    """Unknown client_ids must not be usable or persisted as open clients."""
    provider, test_db = provider_db
    client = test_db.run(provider.get_client("never-registered-client"))
    assert client is None
    assert test_db.run(test_db.all_client_ids()) == []


def test_get_client_returns_registered_client(provider_db):
    """Clients registered via the dynamic registration endpoint remain usable."""
    provider, test_db = provider_db
    test_db.run(provider.register_client(_client_info()))

    client = test_db.run(provider.get_client("test-client"))
    assert client is not None
    assert client.client_id == "test-client"
    assert test_db.run(test_db.all_client_ids()) == ["test-client"]


def test_stored_client_validates_redirect_uri_strictly(provider_db):
    """A stored client (including legacy is_open rows) must not accept any redirect_uri.

    The authorization code is delivered to the redirect_uri, so an arbitrary
    redirect_uri would leak a victim's code to an attacker-controlled origin.
    """
    provider, test_db = provider_db
    test_db.run(provider.register_client(_client_info()))

    client = test_db.run(provider.get_client("test-client"))
    assert client is not None

    from mcp.shared.auth import InvalidRedirectUriError
    from pydantic import AnyUrl

    with pytest.raises(InvalidRedirectUriError):
        client.validate_redirect_uri(AnyUrl("https://attacker.example.com/callback"))

    accepted = client.validate_redirect_uri(AnyUrl("https://example.com/callback"))
    assert str(accepted) == "https://example.com/callback"


def test_legacy_open_client_rows_are_not_honored(provider_db):
    """Rows persisted by the old automatic client registration must not be open."""
    provider, test_db = provider_db
    test_db.run(provider.register_client(_client_info()))

    # Simulate a legacy auto-registered row by flipping is_open directly
    async def _flip():
        async with test_db.session_factory() as session:
            row = await session.get(db_models.McpClient, "test-client")
            row.is_open = True
            await session.commit()

    test_db.run(_flip())

    client = test_db.run(provider.get_client("test-client"))
    assert client is not None

    from mcp.shared.auth import InvalidRedirectUriError
    from pydantic import AnyUrl

    with pytest.raises(InvalidRedirectUriError):
        client.validate_redirect_uri(AnyUrl("https://attacker.example.com/callback"))


def test_exchange_authorization_code_rejects_empty_scopes(provider_db):
    """Issuance must fail closed for an empty-scope authorization code."""
    provider, test_db = provider_db
    provider._auth_codes["empty-scope-code"] = _auth_code("empty-scope-code", [])

    with pytest.raises(TokenError) as exc_info:
        test_db.run(provider.exchange_authorization_code(_client_info(), _auth_code("empty-scope-code", [])))
    assert exc_info.value.error == "invalid_scope"


def test_exchange_refresh_token_rejects_empty_scopes(provider_db):
    """Refreshing must not mint an unscoped session either."""
    provider, test_db = provider_db
    refresh = RefreshToken(
        token="empty-scope-refresh",
        client_id="test-client",
        scopes=[],
        subject="user@example.com",
    )

    with pytest.raises(TokenError) as exc_info:
        test_db.run(provider.exchange_refresh_token(_client_info(), refresh, []))
    assert exc_info.value.error == "invalid_scope"


def test_exchange_authorization_code_issues_scoped_tokens(provider_db):
    """Happy path: valid scopes still issue usable tokens."""
    provider, test_db = provider_db
    provider._auth_codes["scoped-code"] = _auth_code("scoped-code", ["reasons:read"])

    token = test_db.run(provider.exchange_authorization_code(_client_info(), _auth_code("scoped-code", ["reasons:read"])))
    assert token.access_token and token.refresh_token

    loaded = test_db.run(provider.load_access_token(token.access_token))
    assert loaded is not None
    assert loaded.scopes == ["reasons:read"]

    refresh = test_db.run(provider.load_refresh_token(_client_info(), token.refresh_token))
    assert refresh is not None
    assert refresh.scopes == ["reasons:read"]

    refreshed = test_db.run(provider.exchange_refresh_token(_client_info(), refresh, ["reasons:read"]))
    assert refreshed.access_token
