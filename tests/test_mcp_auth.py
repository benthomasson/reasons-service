"""Tests for the MCP OAuth provider's open-client (`is_open`) handling.

These exercise the `_OpenClient` `isinstance` path in
`ReasonsOAuthProvider.register_client` — the branch that decides whether a
dynamically registered client is persisted as open (permissive redirect_uri
validation) or as a standard client.

The provider is pointed at a throwaway SQLite database so no real
PostgreSQL/Google credentials are needed.
"""

import os
from unittest.mock import patch

import pytest
from mcp.shared.auth import OAuthClientInformationFull
from pydantic import AnyUrl
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite://")
os.environ.setdefault("DATABASE_URL_SYNC", "sqlite://")

from reasons_service.db.models import Base, McpClient  # noqa: E402
from reasons_service.mcp_auth import (  # noqa: E402
    ReasonsOAuthProvider,
    _OpenClient,
)


@pytest.fixture
def session_factory(tmp_path):
    """Async session factory bound to a fresh SQLite file database."""
    db_path = tmp_path / "mcp_auth_test.db"
    sync_engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(sync_engine)
    sync_engine.dispose()

    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", poolclass=NullPool)
    yield async_sessionmaker(engine, expire_on_commit=False)
    engine.sync_engine.dispose()


@pytest.fixture
def provider(session_factory):
    """A provider whose sessions hit the throwaway database."""
    with patch("reasons_service.mcp_auth.async_session", session_factory):
        yield ReasonsOAuthProvider(
            google_client_id="google-client-id",
            google_client_secret="google-client-secret",
            callback_url="https://example.test/oauth/callback",
        )


async def _is_open(session_factory, client_id):
    """Read the persisted `is_open` flag for a client id."""
    async with session_factory() as session:
        row = await session.get(McpClient, client_id)
        return row.is_open if row else None


def _open_client(client_id="open-client"):
    return _OpenClient(
        client_id=client_id,
        redirect_uris=["https://placeholder.invalid/callback"],
        token_endpoint_auth_method="none",
    )


def _standard_client(client_id="standard-client"):
    return OAuthClientInformationFull(
        client_id=client_id,
        client_name="Standard client",
        redirect_uris=["https://client.example.test/callback"],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="none",
        scope="reasons:read",
    )


@pytest.mark.asyncio
async def test_register_open_client_persists_is_open_true(provider, session_factory):
    """register_client sees an _OpenClient instance and stores is_open=True."""
    await provider.register_client(_open_client())

    assert await _is_open(session_factory, "open-client") is True


@pytest.mark.asyncio
async def test_register_standard_client_persists_is_open_false(provider, session_factory):
    """register_client sees a plain OAuthClientInformationFull and stores is_open=False."""
    await provider.register_client(_standard_client())

    assert await _is_open(session_factory, "standard-client") is False


@pytest.mark.asyncio
async def test_open_client_round_trips_as_open_client(provider, session_factory):
    """A registered _OpenClient is reconstructed as _OpenClient by get_client."""
    await provider.register_client(_open_client())

    client = await provider.get_client("open-client")

    assert isinstance(client, _OpenClient)
    # The open behaviour is preserved: any redirect_uri the client supplies is accepted.
    assert client.validate_redirect_uri(
        AnyUrl("https://other.example.test/callback")
    ) == AnyUrl("https://other.example.test/callback")


@pytest.mark.asyncio
async def test_standard_client_round_trips_as_standard_client(provider, session_factory):
    """A registered plain client is reconstructed as OAuthClientInformationFull."""
    await provider.register_client(_standard_client())

    client = await provider.get_client("standard-client")

    assert not isinstance(client, _OpenClient)
    assert type(client) is OAuthClientInformationFull
    assert client.client_name == "Standard client"


@pytest.mark.asyncio
async def test_re_registering_standard_client_clears_open_flag(provider, session_factory):
    """The update branch also evaluates the isinstance check, flipping is_open."""
    await provider.register_client(_open_client())
    assert await _is_open(session_factory, "open-client") is True

    # Same client_id, now registered as a standard (non-open) client.
    await provider.register_client(_standard_client(client_id="open-client"))

    assert await _is_open(session_factory, "open-client") is False
    client = await provider.get_client("open-client")
    assert type(client) is OAuthClientInformationFull


@pytest.mark.asyncio
async def test_re_registering_open_client_restores_open_flag(provider, session_factory):
    """The update branch keeps is_open=True when an _OpenClient is re-registered."""
    await provider.register_client(_standard_client())
    assert await _is_open(session_factory, "standard-client") is False

    await provider.register_client(_open_client(client_id="standard-client"))

    assert await _is_open(session_factory, "standard-client") is True
    client = await provider.get_client("standard-client")
    assert isinstance(client, _OpenClient)
