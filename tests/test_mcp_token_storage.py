"""Tests for MCP access-token storage: hashed keys and datetime expiry."""

import time
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from reasons_service.mcp_auth import (
    ACCESS_TOKEN_TTL_SECONDS,
    ReasonsOAuthProvider,
    _access_token_from_row,
    _hash_token,
)
from reasons_service.db.models import McpAccessToken


# --- hashing -------------------------------------------------------------


def test_hash_token_is_sha256_hex_digest():
    import hashlib

    raw = "some-bearer-token"
    assert _hash_token(raw) == hashlib.sha256(raw.encode()).hexdigest()
    assert len(_hash_token(raw)) == 64
    assert _hash_token(raw) != raw


def test_hash_token_is_deterministic_and_collision_free_per_token():
    assert _hash_token("a") != _hash_token("b")
    assert _hash_token("a") == _hash_token("a")


# --- row -> AccessToken conversion ----------------------------------------


def test_access_token_from_row_returns_unix_expiry_and_plaintext_token():
    raw = "plaintext-token-value"
    expires = datetime.now(timezone.utc) + timedelta(seconds=3600)
    row = McpAccessToken(
        token_hash=_hash_token(raw),
        client_id="client-1",
        scopes=["reasons:read"],
        expires_at=expires,
        resource="https://api.example.com",
        subject="alice@example.com",
    )

    token = _access_token_from_row(row, raw)

    assert token.token == raw
    assert token.client_id == "client-1"
    assert token.scopes == ["reasons:read"]
    assert token.subject == "alice@example.com"
    assert token.expires_at == expires.timestamp()
    assert abs(token.expires_at - time.time()) < 86400  # sane unix seconds


def test_access_token_from_row_handles_null_expiry():
    row = McpAccessToken(
        token_hash=_hash_token("x"),
        client_id="client-1",
        expires_at=None,
    )
    token = _access_token_from_row(row, "x")
    assert token.expires_at is None


def test_access_token_from_row_treats_naive_datetime_as_utc():
    """SQLite returns naive datetimes for DateTime(timezone=True) columns."""
    naive = datetime(2026, 12, 20, 12, 0, 0)
    row = McpAccessToken(
        token_hash=_hash_token("x"),
        client_id="client-1",
        expires_at=naive,
    )
    token = _access_token_from_row(row, "x")
    assert token.expires_at == naive.replace(tzinfo=timezone.utc).timestamp()


# --- token issuance -------------------------------------------------------


def _make_provider():
    return ReasonsOAuthProvider("g-client", "g-secret", "https://callback")


def _make_session_mock(captured):
    """Build an async_session() context manager that records added rows."""
    session = MagicMock()
    session.add = MagicMock(side_effect=lambda obj: captured.append(obj))
    session.commit = AsyncMock()
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=session)
    ctx.__aexit__ = AsyncMock(return_value=False)
    return ctx


def _make_code(scopes=("reasons:read",), subject="alice@example.com"):
    code = MagicMock()
    code.code = "auth-code"
    code.scopes = list(scopes)
    code.resource = "https://api.example.com"
    code.subject = subject
    return code


@pytest.mark.asyncio
async def test_exchange_authorization_code_stores_hash_not_plaintext():
    captured = []
    with patch("reasons_service.mcp_auth.async_session", return_value=_make_session_mock(captured)):
        provider = _make_provider()
        oauth_token = await provider.exchange_authorization_code(
            MagicMock(client_id="client-1"), _make_code()
        )

    access_rows = [r for r in captured if isinstance(r, McpAccessToken)]
    assert len(access_rows) == 1
    row = access_rows[0]

    # The raw bearer token must not appear anywhere in the stored row.
    assert row.token_hash == _hash_token(oauth_token.access_token)
    assert oauth_token.access_token not in row.token_hash
    assert oauth_token.access_token != row.token_hash
    assert not hasattr(row, "token")

    # Expiry is stored as a timezone-aware datetime, not a Unix int.
    assert isinstance(row.expires_at, datetime)
    assert row.expires_at.tzinfo is not None
    expected = datetime.now(timezone.utc) + timedelta(seconds=ACCESS_TOKEN_TTL_SECONDS)
    assert abs((row.expires_at - expected).total_seconds()) < 5


@pytest.mark.asyncio
async def test_exchange_refresh_token_stores_hash_not_plaintext():
    captured = []
    with patch("reasons_service.mcp_auth.async_session", return_value=_make_session_mock(captured)):
        provider = _make_provider()
        refresh_token = MagicMock()
        refresh_token.scopes = ["reasons:read"]
        refresh_token.subject = "alice@example.com"
        refresh_token.token = "old-refresh"
        oauth_token = await provider.exchange_refresh_token(
            MagicMock(client_id="client-1"), refresh_token, []
        )

    access_rows = [r for r in captured if isinstance(r, McpAccessToken)]
    assert len(access_rows) == 1
    row = access_rows[0]

    assert row.token_hash == _hash_token(oauth_token.access_token)
    assert oauth_token.access_token != row.token_hash
    assert isinstance(row.expires_at, datetime)
    assert row.expires_at.tzinfo is not None


# --- token lookup ---------------------------------------------------------


@pytest.mark.asyncio
async def test_load_access_token_looks_up_by_hash():
    raw = "bearer-token-abc"
    row = McpAccessToken(
        token_hash=_hash_token(raw),
        client_id="client-1",
        scopes=["reasons:read"],
        expires_at=datetime.now(timezone.utc) + timedelta(seconds=3600),
        subject="alice@example.com",
    )
    session = MagicMock()
    session.get = AsyncMock(return_value=row)
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=session)
    ctx.__aexit__ = AsyncMock(return_value=False)

    with patch("reasons_service.mcp_auth.async_session", return_value=ctx):
        provider = _make_provider()
        token = await provider.load_access_token(raw)

    session.get.assert_awaited_once_with(McpAccessToken, _hash_token(raw))
    assert token is not None
    assert token.token == raw
    assert token.subject == "alice@example.com"


# --- token revocation -----------------------------------------------------


@pytest.mark.asyncio
async def test_revoke_token_deletes_by_hash():
    session = MagicMock()
    session.execute = AsyncMock()
    session.commit = AsyncMock()
    ctx = MagicMock()
    ctx.__aenter__ = AsyncMock(return_value=session)
    ctx.__aexit__ = AsyncMock(return_value=False)

    from mcp.server.auth.provider import AccessToken

    raw = "bearer-token-xyz"
    access = AccessToken(
        token=raw,
        client_id="client-1",
        scopes=["reasons:read"],
        expires_at=time.time() + 3600,
        subject="alice@example.com",
    )

    with patch("reasons_service.mcp_auth.async_session", return_value=ctx):
        provider = _make_provider()
        await provider.revoke_token(access)

    executed = session.execute.await_args_list[0]
    clause = executed.args[0]
    compiled = clause.compile(compile_kwargs={"literal_binds": True})
    assert "mcp_access_tokens" in str(compiled)
    assert "token_hash" in str(compiled)
    assert raw not in str(compiled)
