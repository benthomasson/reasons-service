"""Tests for MCP OAuth provider token persistence — issue #220.

Raw bearer tokens must never be written to the database: only their
SHA-256 digests are stored in `mcp_access_tokens.token_hash` /
`mcp_refresh_tokens.token_hash`, matching the ApiKey.key_hash pattern.
"""

import asyncio
import hashlib
import secrets
from unittest.mock import patch

from pydantic import AnyUrl
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from mcp.server.auth.provider import AccessToken, AuthorizationCode, RefreshToken
from mcp.shared.auth import OAuthClientInformationFull

from reasons_service.db.models import Base, McpAccessToken, McpRefreshToken
from reasons_service.mcp_auth import ReasonsOAuthProvider, _hash_token


def _make_client(client_id: str = "client-1") -> OAuthClientInformationFull:
    return OAuthClientInformationFull(
        client_id=client_id,
        redirect_uris=[AnyUrl("https://client.example.com/cb")],
        token_endpoint_auth_method="none",
    )


def _make_auth_code(subject: str = "alice@example.com") -> AuthorizationCode:
    return AuthorizationCode(
        code="auth-code-123",
        scopes=["reasons:read"],
        expires_at=9999999999,
        client_id="client-1",
        code_challenge="",
        redirect_uri=AnyUrl("https://client.example.com/cb"),
        redirect_uri_provided_explicitly=True,
        resource=None,
        subject=subject,
    )


async def _make_provider_with_db() -> tuple[ReasonsOAuthProvider, async_sessionmaker]:
    """Build a provider backed by a real in-memory SQLite database."""
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    provider = ReasonsOAuthProvider("gid", "gsecret", "https://example.com/cb")
    return provider, session_factory


# ---------------------------------------------------------------------------
# The hash helper
# ---------------------------------------------------------------------------


def test_hash_token_is_sha256_hex_digest():
    raw = secrets.token_urlsafe(32)
    assert _hash_token(raw) == hashlib.sha256(raw.encode()).hexdigest()
    # The digest is not the raw token — no plaintext leaks into storage.
    assert _hash_token(raw) != raw
    assert len(_hash_token(raw)) == 64


def test_hash_token_is_deterministic():
    assert _hash_token("abc") == _hash_token("abc")
    assert _hash_token("abc") != _hash_token("abd")


# ---------------------------------------------------------------------------
# The models expose token_hash, not token
# ---------------------------------------------------------------------------


def test_mcp_token_models_use_token_hash_primary_key():
    assert "token_hash" in McpAccessToken.__table__.columns
    assert "token" not in McpAccessToken.__table__.columns
    assert McpAccessToken.__table__.columns["token_hash"].primary_key

    assert "token_hash" in McpRefreshToken.__table__.columns
    assert "token" not in McpRefreshToken.__table__.columns
    assert McpRefreshToken.__table__.columns["token_hash"].primary_key


# ---------------------------------------------------------------------------
# Issue / load / refresh / revoke round trip against a real database
# ---------------------------------------------------------------------------


def test_issued_tokens_are_stored_hashed():
    asyncio.run(_scenario_issued_tokens_are_stored_hashed())


async def _scenario_issued_tokens_are_stored_hashed():
    provider, session_factory = await _make_provider_with_db()
    client = _make_client()

    with patch("reasons_service.mcp_auth.async_session", session_factory):
        issued = await provider.exchange_authorization_code(client, _make_auth_code())

    assert issued.access_token and issued.refresh_token

    async with session_factory() as session:
        access_rows = (await session.execute(select(McpAccessToken))).scalars().all()
        refresh_rows = (await session.execute(select(McpRefreshToken))).scalars().all()

    assert len(access_rows) == 1
    assert access_rows[0].token_hash == _hash_token(issued.access_token)
    assert access_rows[0].token_hash != issued.access_token

    assert len(refresh_rows) == 1
    assert refresh_rows[0].token_hash == _hash_token(issued.refresh_token)
    assert refresh_rows[0].token_hash != issued.refresh_token


def test_load_access_token_round_trip():
    asyncio.run(_scenario_load_access_token_round_trip())


async def _scenario_load_access_token_round_trip():
    provider, session_factory = await _make_provider_with_db()
    client = _make_client()

    with patch("reasons_service.mcp_auth.async_session", session_factory):
        issued = await provider.exchange_authorization_code(client, _make_auth_code())

        # The returned AccessToken still carries the raw token so callers
        # (resource server verification) can use it.
        loaded = await provider.load_access_token(issued.access_token)
        assert loaded is not None
        assert isinstance(loaded, AccessToken)
        assert loaded.token == issued.access_token
        assert loaded.client_id == "client-1"
        assert loaded.scopes == ["reasons:read"]
        assert loaded.subject == "alice@example.com"

        # Unknown tokens do not resolve.
        assert await provider.load_access_token("not-a-real-token") is None


def test_load_refresh_token_round_trip():
    asyncio.run(_scenario_load_refresh_token_round_trip())


async def _scenario_load_refresh_token_round_trip():
    provider, session_factory = await _make_provider_with_db()
    client = _make_client()

    with patch("reasons_service.mcp_auth.async_session", session_factory):
        issued = await provider.exchange_authorization_code(client, _make_auth_code())

        loaded = await provider.load_refresh_token(client, issued.refresh_token)
        assert loaded is not None
        assert isinstance(loaded, RefreshToken)
        assert loaded.token == issued.refresh_token
        assert loaded.subject == "alice@example.com"

        # A different client cannot use this refresh token.
        other = _make_client(client_id="other-client")
        assert await provider.load_refresh_token(other, issued.refresh_token) is None

        # Unknown refresh tokens do not resolve.
        assert await provider.load_refresh_token(client, "not-a-real-token") is None


def test_refresh_rotation_deletes_hashed_rows():
    asyncio.run(_scenario_refresh_rotation_deletes_hashed_rows())


async def _scenario_refresh_rotation_deletes_hashed_rows():
    provider, session_factory = await _make_provider_with_db()
    client = _make_client()

    with patch("reasons_service.mcp_auth.async_session", session_factory):
        issued = await provider.exchange_authorization_code(client, _make_auth_code())
        old_refresh = await provider.load_refresh_token(client, issued.refresh_token)

        rotated = await provider.exchange_refresh_token(client, old_refresh, [])

    assert rotated.access_token != issued.access_token
    assert rotated.refresh_token != issued.refresh_token

    async with session_factory() as session:
        access_rows = (await session.execute(select(McpAccessToken))).scalars().all()
        refresh_rows = (await session.execute(select(McpRefreshToken))).scalars().all()

    assert len(access_rows) == 1
    assert access_rows[0].token_hash == _hash_token(rotated.access_token)
    assert len(refresh_rows) == 1
    assert refresh_rows[0].token_hash == _hash_token(rotated.refresh_token)


def test_revoke_token_removes_hashed_row():
    asyncio.run(_scenario_revoke_token_removes_hashed_row())


async def _scenario_revoke_token_removes_hashed_row():
    provider, session_factory = await _make_provider_with_db()
    client = _make_client()

    with patch("reasons_service.mcp_auth.async_session", session_factory):
        issued = await provider.exchange_authorization_code(client, _make_auth_code())

        access = await provider.load_access_token(issued.access_token)
        refresh = await provider.load_refresh_token(client, issued.refresh_token)

        await provider.revoke_token(access)
        assert await provider.load_access_token(issued.access_token) is None

        await provider.revoke_token(refresh)
        assert await provider.load_refresh_token(client, issued.refresh_token) is None

    async with session_factory() as session:
        assert (await session.execute(select(McpAccessToken))).scalars().first() is None
        assert (await session.execute(select(McpRefreshToken))).scalars().first() is None
