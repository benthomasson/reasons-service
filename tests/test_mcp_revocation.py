"""Tests for MCP OAuth token revocation.

Revoking either token type must cascade to the other: an access token and
its refresh token are linked by (client_id, subject), which is the linkage
used when tokens are issued and rotated.
"""

import time
from unittest.mock import patch

import pytest
from sqlalchemy import NullPool, create_engine, func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from reasons_service.db.models import McpAccessToken, McpRefreshToken
from reasons_service.mcp_auth import ReasonsOAuthProvider


# --- Helpers ---


def _access_token(**kwargs):
    from mcp.server.auth.provider import AccessToken

    defaults = {
        "token": "access-1",
        "client_id": "client-a",
        "scopes": ["reasons:read"],
        "subject": "alice@example.com",
    }
    defaults.update(kwargs)
    return AccessToken(**defaults)


def _refresh_token(**kwargs):
    from mcp.server.auth.provider import RefreshToken

    defaults = {
        "token": "refresh-1",
        "client_id": "client-a",
        "scopes": ["reasons:read"],
        "subject": "alice@example.com",
    }
    defaults.update(kwargs)
    return RefreshToken(**defaults)


@pytest.fixture
def session_factory(tmp_path):
    """A session factory bound to a temp SQLite DB with the MCP token tables.

    Patches the session factory the OAuth provider uses so all of its
    persistence goes to the temp database.
    """
    db_path = tmp_path / "mcp_tokens.db"

    sync_engine = create_engine(f"sqlite:///{db_path}")
    McpAccessToken.__table__.create(sync_engine)
    McpRefreshToken.__table__.create(sync_engine)
    sync_engine.dispose()

    # NullPool so each session's connection is closed with the session; the
    # teardown below runs outside the event loop and cannot await a dispose.
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_path}", poolclass=NullPool)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    with patch("reasons_service.mcp_auth.async_session", factory):
        yield factory
    engine.sync_engine.dispose()


@pytest.fixture
def provider():
    return ReasonsOAuthProvider(
        "google-client-id", "google-secret", "http://localhost:8000/mcp/callback"
    )


async def _seed(session_factory, *, client_id, subject, access_tokens=(), refresh_tokens=()):
    """Insert access/refresh token rows for a client+subject."""
    async with session_factory() as session:
        for token in access_tokens:
            session.add(McpAccessToken(
                token=token,
                client_id=client_id,
                scopes=["reasons:read"],
                expires_at=int(time.time()) + 3600,
                subject=subject,
            ))
        for token in refresh_tokens:
            session.add(McpRefreshToken(
                token=token,
                client_id=client_id,
                scopes=["reasons:read"],
                subject=subject,
            ))
        await session.commit()


async def _count(session_factory, model, **filters):
    async with session_factory() as session:
        stmt = select(func.count()).select_from(model)
        for column, value in filters.items():
            stmt = stmt.where(getattr(model, column) == value)
        return (await session.execute(stmt)).scalar_one()


# --- Access token revocation cascades to refresh tokens ---


class TestRevokeAccessToken:
    @pytest.mark.asyncio
    async def test_revoking_access_token_deletes_its_refresh_token(self, provider, session_factory):
        """The whole session dies when the access token is revoked."""
        await _seed(
            session_factory,
            client_id="client-a",
            subject="alice@example.com",
            access_tokens=["access-1"],
            refresh_tokens=["refresh-1"],
        )

        await provider.revoke_token(_access_token(token="access-1"))

        assert await _count(session_factory, McpAccessToken, token="access-1") == 0
        assert await _count(session_factory, McpRefreshToken, token="refresh-1") == 0

    @pytest.mark.asyncio
    async def test_revoking_access_token_keeps_other_subjects(self, provider, session_factory):
        """Cascade is scoped to the client+subject pair, not the whole client."""
        await _seed(
            session_factory,
            client_id="client-a",
            subject="alice@example.com",
            access_tokens=["alice-access"],
            refresh_tokens=["alice-refresh"],
        )
        await _seed(
            session_factory,
            client_id="client-a",
            subject="bob@example.com",
            access_tokens=["bob-access"],
            refresh_tokens=["bob-refresh"],
        )

        await provider.revoke_token(_access_token(token="alice-access"))

        assert await _count(session_factory, McpAccessToken, token="alice-access") == 0
        assert await _count(session_factory, McpRefreshToken, token="alice-refresh") == 0
        assert await _count(session_factory, McpAccessToken, token="bob-access") == 1
        assert await _count(session_factory, McpRefreshToken, token="bob-refresh") == 1


# --- Refresh token revocation cascades to access tokens ---


class TestRevokeRefreshToken:
    @pytest.mark.asyncio
    async def test_revoking_refresh_token_deletes_outstanding_access_tokens(self, provider, session_factory):
        """Revoking the refresh token invalidates already-issued access tokens."""
        await _seed(
            session_factory,
            client_id="client-a",
            subject="alice@example.com",
            access_tokens=["access-1", "access-2"],
            refresh_tokens=["refresh-1"],
        )

        await provider.revoke_token(_refresh_token(token="refresh-1"))

        assert await _count(session_factory, McpRefreshToken, token="refresh-1") == 0
        assert await _count(session_factory, McpAccessToken, token="access-1") == 0
        assert await _count(session_factory, McpAccessToken, token="access-2") == 0

    @pytest.mark.asyncio
    async def test_revoking_refresh_token_keeps_other_clients(self, provider, session_factory):
        """Tokens belonging to a different client are untouched."""
        await _seed(
            session_factory,
            client_id="client-a",
            subject="alice@example.com",
            access_tokens=["a-access"],
            refresh_tokens=["a-refresh"],
        )
        await _seed(
            session_factory,
            client_id="client-b",
            subject="alice@example.com",
            access_tokens=["b-access"],
            refresh_tokens=["b-refresh"],
        )

        await provider.revoke_token(_refresh_token(token="a-refresh", client_id="client-a"))

        assert await _count(session_factory, McpAccessToken, token="a-access") == 0
        assert await _count(session_factory, McpRefreshToken, token="a-refresh") == 0
        assert await _count(session_factory, McpAccessToken, token="b-access") == 1
        assert await _count(session_factory, McpRefreshToken, token="b-refresh") == 1


# --- Idempotency and unlinkable tokens ---


class TestRevokeEdgeCases:
    @pytest.mark.asyncio
    async def test_revoking_unknown_token_is_a_noop(self, provider, session_factory):
        """Revoking a token that does not exist deletes nothing (RFC 7009)."""
        await _seed(
            session_factory,
            client_id="client-a",
            subject="alice@example.com",
            access_tokens=["access-1"],
            refresh_tokens=["refresh-1"],
        )

        await provider.revoke_token(_access_token(token="access-unknown"))

        assert await _count(session_factory, McpAccessToken, token="access-1") == 1
        assert await _count(session_factory, McpRefreshToken, token="refresh-1") == 1

    @pytest.mark.asyncio
    async def test_revocation_is_idempotent(self, provider, session_factory):
        """Revoking an already-revoked token does nothing on the second call."""
        await _seed(
            session_factory,
            client_id="client-a",
            subject="alice@example.com",
            access_tokens=["access-1"],
            refresh_tokens=["refresh-1"],
        )

        await provider.revoke_token(_refresh_token(token="refresh-1"))
        await provider.revoke_token(_refresh_token(token="refresh-1"))

        assert await _count(session_factory, McpRefreshToken) == 0
        assert await _count(session_factory, McpAccessToken) == 0

    @pytest.mark.asyncio
    async def test_access_token_without_subject_only_removes_itself(self, provider, session_factory):
        """A NULL subject cannot be linked, so no counterpart is deleted."""
        await _seed(
            session_factory,
            client_id="client-a",
            subject=None,
            access_tokens=["access-1"],
            refresh_tokens=["refresh-1"],
        )

        await provider.revoke_token(_access_token(token="access-1", subject=None))

        assert await _count(session_factory, McpAccessToken, token="access-1") == 0
        assert await _count(session_factory, McpRefreshToken, token="refresh-1") == 1

    @pytest.mark.asyncio
    async def test_refresh_token_without_subject_only_removes_itself(self, provider, session_factory):
        """A NULL subject cannot be linked, so no counterpart is deleted."""
        await _seed(
            session_factory,
            client_id="client-a",
            subject=None,
            access_tokens=["access-1"],
            refresh_tokens=["refresh-1"],
        )

        await provider.revoke_token(_refresh_token(token="refresh-1", subject=None))

        assert await _count(session_factory, McpRefreshToken, token="refresh-1") == 0
        assert await _count(session_factory, McpAccessToken, token="access-1") == 1
