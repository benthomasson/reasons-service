"""Test that MCP authorization codes are shared across provider instances.

Authorization codes are persisted to the database rather than kept in an
in-process dictionary, so the worker that issues a code (the OAuth callback
handler) does not have to be the worker that exchanges it (the token endpoint).
"""

import asyncio
import time

import pytest
from mcp.server.auth.provider import AuthorizationCode
from mcp.shared.auth import OAuthClientInformationFull
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from reasons_service.db.models import Base
from reasons_service.mcp_auth import ReasonsOAuthProvider

REDIRECT_URI = "http://localhost:3030/callback"
SCOPES = ["reasons:read", "reasons:propose"]


@pytest.fixture
def sqlite_session():
    """Back the provider's DB access with a shared SQLite database."""
    engine = create_async_engine("sqlite+aiosqlite://")

    async def _create():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    asyncio.run(_create())
    maker = async_sessionmaker(engine, expire_on_commit=False)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("reasons_service.mcp_auth.async_session", maker)
        yield maker
    asyncio.run(engine.dispose())


@pytest.fixture
def client_info():
    return OAuthClientInformationFull(
        client_id="test-client",
        client_name="Test Client",
        redirect_uris=[REDIRECT_URI],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="none",
    )


def _make_code(code="code-123", client_id="test-client", expires_in=600):
    return AuthorizationCode(
        code=code,
        scopes=SCOPES,
        expires_at=time.time() + expires_in,
        client_id=client_id,
        code_challenge="challenge-abc",
        redirect_uri=REDIRECT_URI,
        redirect_uri_provided_explicitly=False,
        resource="https://reasons.example.com",
        subject="alice@example.com",
    )


def test_authorization_code_is_shared_across_provider_instances(sqlite_session, client_info):
    """A code saved by one provider instance is loadable by a different one."""
    issuing = ReasonsOAuthProvider("gid", "gsecret", "https://issuer/oauth/callback")
    exchanging = ReasonsOAuthProvider("gid", "gsecret", "https://issuer/oauth/callback")

    asyncio.run(issuing.save_authorization_code(_make_code()))

    loaded = asyncio.run(exchanging.load_authorization_code(client_info, "code-123"))
    assert loaded is not None
    assert loaded.code == "code-123"
    assert loaded.client_id == "test-client"
    assert loaded.scopes == SCOPES
    assert loaded.subject == "alice@example.com"
    assert loaded.code_challenge == "challenge-abc"
    assert str(loaded.redirect_uri) == REDIRECT_URI
    assert loaded.redirect_uri_provided_explicitly is False
    assert loaded.resource == "https://reasons.example.com"


def test_exchange_authorization_code_removes_code_from_shared_store(sqlite_session, client_info):
    """Exchanging a code consumes it, even for a fresh provider instance."""
    issuing = ReasonsOAuthProvider("gid", "gsecret", "https://issuer/oauth/callback")
    exchanging = ReasonsOAuthProvider("gid", "gsecret", "https://issuer/oauth/callback")
    fresh = ReasonsOAuthProvider("gid", "gsecret", "https://issuer/oauth/callback")

    asyncio.run(issuing.save_authorization_code(_make_code()))

    token = asyncio.run(exchanging.exchange_authorization_code(client_info, _make_code()))
    assert token.access_token
    assert token.refresh_token
    assert token.token_type == "Bearer"

    # The code is gone for any worker, not just the one that exchanged it.
    assert asyncio.run(fresh.load_authorization_code(client_info, "code-123")) is None


def test_unknown_code_is_not_found(sqlite_session, client_info):
    provider = ReasonsOAuthProvider("gid", "gsecret", "https://issuer/oauth/callback")
    assert asyncio.run(provider.load_authorization_code(client_info, "no-such-code")) is None


def test_expired_code_is_not_returned(sqlite_session, client_info):
    provider = ReasonsOAuthProvider("gid", "gsecret", "https://issuer/oauth/callback")
    asyncio.run(provider.save_authorization_code(_make_code(expires_in=-1)))
    assert asyncio.run(provider.load_authorization_code(client_info, "code-123")) is None


def test_code_is_not_returned_to_a_different_client(sqlite_session, client_info):
    other_client = OAuthClientInformationFull(
        client_id="other-client",
        client_name="Other Client",
        redirect_uris=[REDIRECT_URI],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="none",
    )
    provider = ReasonsOAuthProvider("gid", "gsecret", "https://issuer/oauth/callback")
    asyncio.run(provider.save_authorization_code(_make_code()))
    assert asyncio.run(provider.load_authorization_code(other_client, "code-123")) is None
    assert asyncio.run(provider.load_authorization_code(client_info, "code-123")) is not None


def test_provider_has_no_in_memory_code_store():
    """The provider must not keep authorization codes in a process-local dict."""
    provider = ReasonsOAuthProvider("gid", "gsecret", "https://issuer/oauth/callback")
    assert not hasattr(provider, "_auth_codes")
