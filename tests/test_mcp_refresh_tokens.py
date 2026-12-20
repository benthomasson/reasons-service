"""Tests for MCP refresh-token expiry (issue #218).

`McpRefreshToken` rows must be created with `expires_at` in both the
authorization-code exchange and the refresh rotation paths, so that the
token endpoint's timestamp expiry check actually invalidates them.
"""

import asyncio
import time
from contextlib import asynccontextmanager
from unittest.mock import patch

from pydantic import AnyUrl
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from reasons_service.db.models import Base, McpAccessToken, McpRefreshToken
from reasons_service.mcp_auth import (
    ACCESS_TOKEN_TTL,
    REFRESH_TOKEN_TTL,
    ReasonsOAuthProvider,
)

CLIENT_ID = "test-client"
SUBJECT = "alice@example.com"


def _make_client():
    from mcp.shared.auth import OAuthClientInformationFull

    return OAuthClientInformationFull(
        client_id=CLIENT_ID,
        redirect_uris=["https://client.example.com/callback"],
    )


def _make_authorization_code():
    from mcp.server.auth.provider import AuthorizationCode

    return AuthorizationCode(
        code="auth-code-123",
        scopes=["reasons:read"],
        expires_at=time.time() + 600,
        client_id=CLIENT_ID,
        code_challenge="challenge",
        redirect_uri=AnyUrl("https://client.example.com/callback"),
        redirect_uri_provided_explicitly=True,
        subject=SUBJECT,
    )


@asynccontextmanager
async def _patched_db():
    """In-memory async SQLite session factory patched in place of async_session."""
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    with patch("reasons_service.mcp_auth.async_session", factory):
        yield factory
    await engine.dispose()


def _make_provider():
    return ReasonsOAuthProvider(
        google_client_id="google-client-id",
        google_client_secret="google-client-secret",
        callback_url="https://example.com/mcp/oauth/callback",
    )


async def _get_refresh_row(factory, token: str):
    async with factory() as session:
        result = await session.execute(
            select(McpRefreshToken).where(McpRefreshToken.token == token)
        )
        return result.scalar_one_or_none()


async def _get_access_tokens(factory):
    async with factory() as session:
        result = await session.execute(select(McpAccessToken))
        return {row.token for row in result.scalars()}


def test_exchange_authorization_code_sets_refresh_token_expiry():
    async def scenario():
        provider = _make_provider()
        async with _patched_db() as factory:
            tokens = await provider.exchange_authorization_code(
                _make_client(), _make_authorization_code()
            )

            row = await _get_refresh_row(factory, tokens.refresh_token)
            assert row is not None
            assert row.expires_at is not None
            now = int(time.time())
            # Expires in the future, at the refresh-token TTL...
            assert now < row.expires_at <= now + REFRESH_TOKEN_TTL
            # ...and outlives the paired 24-hour access token.
            assert row.expires_at > now + ACCESS_TOKEN_TTL
            assert tokens.expires_in == ACCESS_TOKEN_TTL

    asyncio.run(scenario())


def test_exchange_refresh_token_rotates_with_expiry():
    async def scenario():
        provider = _make_provider()
        async with _patched_db() as factory:
            async with factory() as session:
                session.add(McpRefreshToken(
                    token="old-refresh",
                    client_id=CLIENT_ID,
                    scopes=["reasons:read"],
                    subject=SUBJECT,
                ))
                session.add(McpAccessToken(
                    token="old-access",
                    client_id=CLIENT_ID,
                    scopes=["reasons:read"],
                    expires_at=int(time.time()) + 3600,
                    subject=SUBJECT,
                ))
                await session.commit()

            from mcp.server.auth.provider import RefreshToken

            tokens = await provider.exchange_refresh_token(
                _make_client(),
                RefreshToken(
                    token="old-refresh",
                    client_id=CLIENT_ID,
                    scopes=["reasons:read"],
                    subject=SUBJECT,
                ),
                ["reasons:read"],
            )

            # The old refresh token row was deleted...
            assert await _get_refresh_row(factory, "old-refresh") is None
            # ...and its paired access token was revoked while the new one persists.
            access_tokens = await _get_access_tokens(factory)
            assert "old-access" not in access_tokens
            assert tokens.access_token in access_tokens

            row = await _get_refresh_row(factory, tokens.refresh_token)
            assert row is not None
            assert row.expires_at is not None
            now = int(time.time())
            assert now < row.expires_at <= now + REFRESH_TOKEN_TTL

    asyncio.run(scenario())


def test_refresh_token_ttl_outlives_access_token_ttl():
    assert REFRESH_TOKEN_TTL > ACCESS_TOKEN_TTL
