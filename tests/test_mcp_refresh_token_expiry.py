"""Tests for MCP refresh token expiry column (issue #190).

`McpRefreshToken.expires_at` must be NOT NULL so the ORM cannot persist
refresh tokens with a NULL expiry.
"""

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from unittest.mock import patch

from reasons_service.db.models import Base, McpRefreshToken


def test_refresh_token_expires_at_column_is_not_nullable():
    """The ORM column must reject NULL expiry."""
    assert McpRefreshToken.__table__.c.expires_at.nullable is False


def test_refresh_token_expires_at_is_integer():
    """Expiry stays an integer epoch timestamp."""
    assert McpRefreshToken.__table__.c.expires_at.type.__class__.__name__ == "Integer"


def test_schema_sql_marks_refresh_token_expiry_not_null():
    """schema.sql must agree with the model (kept in sync per CLAUDE.md)."""
    from pathlib import Path

    from reasons_service.db import models

    schema_path = Path(models.__file__).parent / "schema.sql"
    table_block = schema_path.read_text().split("mcp_refresh_tokens")[1].split(");")[0]
    assert "expires_at INT NOT NULL" in table_block


@pytest.mark.asyncio
async def test_refresh_token_null_expiry_rejected_by_database(tmp_path):
    """The NOT NULL constraint must be enforced at the database level."""
    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'mcp_test.db'}", echo=False
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as session:
            session.add(McpRefreshToken(
                token="null-expiry-token",
                client_id="test-client",
                scopes=[],
                subject="alice@example.com",
            ))
            with pytest.raises(Exception):
                await session.commit()
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_issuance_populates_refresh_token_expiry(tmp_path):
    """Both token-issuance paths must persist a non-NULL refresh-token expiry."""
    from mcp.server.auth.provider import AuthorizationCode, RefreshToken
    from mcp.shared.auth import OAuthClientInformationFull

    from reasons_service.mcp_auth import ReasonsOAuthProvider

    engine = create_async_engine(
        f"sqlite+aiosqlite:///{tmp_path / 'mcp_test.db'}", echo=False
    )
    try:
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        maker = async_sessionmaker(engine, expire_on_commit=False)

        provider = ReasonsOAuthProvider(
            "client-id", "client-secret", "https://example.test/callback"
        )
        client = OAuthClientInformationFull(
            client_id="test-client",
            redirect_uris=["https://example.test/callback"],
            token_endpoint_auth_method="none",
        )

        with patch("reasons_service.mcp_auth.async_session", maker):
            token = await provider.exchange_authorization_code(
                client,
                AuthorizationCode(
                    code="auth-code",
                    client_id="test-client",
                    scopes=["reasons:read"],
                    expires_at=0,
                    subject="alice@example.com",
                    code_challenge="sOmeCOdeChaLLenGe",
                    redirect_uri="https://example.test/callback",
                    redirect_uri_provided_explicitly=True,
                ),
            )

            async with maker() as session:
                rows = (await session.execute(select(McpRefreshToken))).scalars().all()
            assert len(rows) == 1
            assert rows[0].expires_at is not None
            assert rows[0].expires_at > 0

            # Rotating the refresh token must keep expiry populated too.
            await provider.exchange_refresh_token(
                client,
                RefreshToken(
                    token=token.refresh_token,
                    client_id="test-client",
                    scopes=["reasons:read"],
                    expires_at=rows[0].expires_at,
                    subject="alice@example.com",
                ),
                [],
            )

            async with maker() as session:
                rows = (await session.execute(select(McpRefreshToken))).scalars().all()
            assert len(rows) == 1
            assert rows[0].expires_at is not None
            assert rows[0].expires_at > 0
    finally:
        await engine.dispose()
