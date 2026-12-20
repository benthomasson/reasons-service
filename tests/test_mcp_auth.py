"""MCP OAuth provider client registration behavior (issue #209).

Dynamic client registration must not fabricate open clients for unknown
client_ids: a client that accepts any redirect URI defeats redirect_uri
binding and turns registration into an open-redirect surface.
"""

import asyncio

import pytest
import sqlalchemy
from mcp.shared.auth import InvalidRedirectUriError, OAuthClientInformationFull
from pydantic import AnyUrl
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from reasons_service import mcp_auth
from reasons_service.db.models import Base, McpClient

REGISTERED_URI = "https://client.example.com/callback"
ATTACKER_URI = "https://attacker.example.com/callback"


@pytest.fixture
def loop():
    """Single event loop for the test, so pooled aiosqlite connections stay usable."""
    loop = asyncio.new_event_loop()
    try:
        yield loop
    finally:
        loop.close()


@pytest.fixture
def session_factory(loop):
    """In-memory engine with only the tables the provider touches."""
    engine = create_async_engine("sqlite+aiosqlite://")

    async def create():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all, tables=[McpClient.__table__])
        return async_sessionmaker(engine, expire_on_commit=False)

    try:
        yield loop.run_until_complete(create())
    finally:
        loop.run_until_complete(engine.dispose())


@pytest.fixture
def provider(session_factory, monkeypatch):
    monkeypatch.setattr(mcp_auth, "async_session", session_factory)
    return mcp_auth.ReasonsOAuthProvider(
        google_client_id="google-id",
        google_client_secret="google-secret",
        callback_url="https://server.example.com/oauth/callback",
    )


def _client_info(client_id="client-1", redirect_uris=None):
    return OAuthClientInformationFull(
        client_id=client_id,
        redirect_uris=redirect_uris or [REGISTERED_URI],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="none",
    )


async def _all_clients(session_factory):
    async with session_factory() as session:
        return list((await session.execute(sqlalchemy.select(McpClient))).scalars())


def test_get_client_returns_none_for_unknown_client(provider, session_factory, loop):
    """Unknown client_ids are not fabricated or persisted."""
    client = loop.run_until_complete(provider.get_client("never-registered"))

    assert client is None
    assert loop.run_until_complete(_all_clients(session_factory)) == []


def test_register_client_persists_strict_client(provider, session_factory, loop):
    """Registered clients are stored as strict (non-open) clients."""
    loop.run_until_complete(provider.register_client(_client_info()))

    async def get_row():
        async with session_factory() as session:
            return await session.get(McpClient, "client-1")

    row = loop.run_until_complete(get_row())
    assert row is not None
    assert row.is_open is False
    assert row.client_data["redirect_uris"] == [REGISTERED_URI]


def test_registered_client_round_trips_strictly(provider, loop):
    """A stored client reloads as a strict OAuthClientInformationFull."""
    loop.run_until_complete(provider.register_client(_client_info()))

    client = loop.run_until_complete(provider.get_client("client-1"))

    assert client is not None
    assert type(client) is OAuthClientInformationFull


def test_registered_client_rejects_unregistered_redirect_uri(provider, loop):
    """Redirect URIs not supplied at registration are rejected."""
    loop.run_until_complete(provider.register_client(_client_info()))
    client = loop.run_until_complete(provider.get_client("client-1"))

    assert client.validate_redirect_uri(AnyUrl(REGISTERED_URI)) == AnyUrl(REGISTERED_URI)
    with pytest.raises(InvalidRedirectUriError, match="not registered"):
        client.validate_redirect_uri(AnyUrl(ATTACKER_URI))


def test_legacy_open_rows_are_strict(session_factory, provider, loop):
    """Rows persisted as open clients before the fix are strict now too."""

    async def seed():
        data = _client_info("legacy-open").model_dump(mode="json")
        async with session_factory() as session:
            session.add(McpClient(client_id="legacy-open", client_data=data, is_open=True))
            await session.commit()

    loop.run_until_complete(seed())
    client = loop.run_until_complete(provider.get_client("legacy-open"))

    assert type(client) is OAuthClientInformationFull
    with pytest.raises(InvalidRedirectUriError, match="not registered"):
        client.validate_redirect_uri(AnyUrl(ATTACKER_URI))


def test_open_client_class_is_gone():
    """No open-client implementation remains in the auth provider."""
    assert not hasattr(mcp_auth, "_OpenClient")
