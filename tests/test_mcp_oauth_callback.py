"""Integration test for the auth-enabled Google OAuth callback route.

The /oauth/callback route is only registered when Google OAuth credentials are
configured. These tests force that configuration and exercise the callback
end-to-end against a real SQLite database, verifying that the authorization
code it issues lives in the shared database (not in provider memory) and can
be loaded and exchanged by a completely separate provider instance.
"""

import asyncio
import base64
import json
from unittest.mock import MagicMock, patch

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from reasons_service.db.models import Base, McpAuthorizationCode, User
from reasons_service.mcp_auth import ReasonsOAuthProvider

REDIRECT_URI = "http://localhost:3030/callback"
SCOPES = ["reasons:read", "reasons:propose"]


def _google_id_token(email="alice@example.com"):
    claims = {"email": email, "email_verified": True}
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).decode().rstrip("=")
    return f"header.{payload}.signature"


@pytest.fixture
def shared_db(tmp_path):
    """A SQLite file database shared by every session factory in the process."""
    db_path = tmp_path / "shared.db"
    url = f"sqlite+aiosqlite:///{db_path}"
    engine = create_async_engine(url)

    async def _create():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    asyncio.run(_create())
    asyncio.run(engine.dispose())

    maker = async_sessionmaker(create_async_engine(url), expire_on_commit=False)

    async def _seed_user():
        async with maker() as session:
            session.add(User(email="alice@example.com", role="reader", display_name="Alice"))
            await session.commit()

    asyncio.run(_seed_user())

    # Point every session factory the callback touches at the shared database.
    with patch("reasons_service.db.connection.async_session", maker), patch(
        "reasons_service.mcp_auth.async_session", maker
    ):
        yield maker


@pytest.fixture
def mcp_module(shared_db, monkeypatch):
    """Import reasons_service.mcp with Google OAuth credentials configured."""
    monkeypatch.setenv("GOOGLE_CLIENT_ID", "google-client-id")
    monkeypatch.setenv("GOOGLE_CLIENT_SECRET", "google-client-secret")

    import importlib

    import reasons_service.config as config
    import reasons_service.mcp as module

    # settings is built from the environment at import time; reload config so
    # the credentials are picked up, then reload the mcp module so the provider
    # (and with it the /oauth/callback route) is registered.
    importlib.reload(config)
    module = importlib.reload(module)

    assert module._provider is not None
    yield module


@pytest.fixture
def client_info():
    from mcp.shared.auth import OAuthClientInformationFull

    return OAuthClientInformationFull(
        client_id="test-client",
        client_name="Test Client",
        redirect_uris=[REDIRECT_URI],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="none",
    )


def _register_pending_auth(mcp_module, scopes=SCOPES):
    """Register the pending authorization state the callback consumes."""
    from mcp.server.auth.provider import AuthorizationParams

    provider = mcp_module._provider
    provider._pending_auth["google-state-123"] = {
        "params": AuthorizationParams(
            state="client-state",
            scopes=scopes,
            code_challenge="challenge-abc",
            redirect_uri=REDIRECT_URI,
            redirect_uri_provided_explicitly=False,
            resource=None,
        ),
        "client_id": "test-client",
    }
    return provider


def test_callback_issued_code_is_shared_across_providers(mcp_module, shared_db, client_info):
    """The code issued by the callback is usable by an unrelated provider instance."""
    provider = _register_pending_auth(mcp_module)
    assert not hasattr(provider, "_auth_codes")

    fake_response = MagicMock()
    fake_response.status_code = 200
    fake_response.json.return_value = {"id_token": _google_id_token()}

    app = mcp_module.mcp.streamable_http_app()

    async def _hit_callback():
        transport = ASGITransport(app=app)
        async with AsyncClient(transport=transport, base_url="http://test") as client:
            return await client.get(
                "/oauth/callback",
                params={"code": "google-code", "state": "google-state-123"},
                follow_redirects=False,
            )

    with patch.object(mcp_module.httpx.AsyncClient, "post", return_value=fake_response) as mock_post:
        response = asyncio.run(_hit_callback())

    assert mock_post.await_count == 1
    assert response.status_code == 302, response.text
    location = response.headers["location"]
    assert location.startswith(REDIRECT_URI)

    from urllib.parse import parse_qs, urlparse

    query = parse_qs(urlparse(location).query)
    assert query["state"] == ["client-state"]
    mcp_code = query["code"][0]

    # The code was persisted, not held in provider memory.
    async def _stored_codes():
        async with shared_db() as session:
            return [
                (await session.execute(select(McpAuthorizationCode)))
                .scalars()
                .all()
            ]

    stored = asyncio.run(_stored_codes())
    assert [row.code for row in stored] == [mcp_code]

    # A brand-new provider instance (a different "worker") must be able to
    # load and use the code straight from the database.
    fresh = ReasonsOAuthProvider(
        google_client_id="google-client-id",
        google_client_secret="google-client-secret",
        callback_url="https://reasons.example.com/mcp/oauth/callback",
    )
    loaded = asyncio.run(fresh.load_authorization_code(client_info, mcp_code))
    assert loaded is not None
    assert loaded.subject == "alice@example.com"
    assert loaded.client_id == "test-client"
    assert loaded.scopes == SCOPES
    assert loaded.code_challenge == "challenge-abc"
    assert str(loaded.redirect_uri) == REDIRECT_URI

    token = asyncio.run(fresh.exchange_authorization_code(client_info, loaded))
    assert token.access_token
    assert token.refresh_token

    # The code is consumed for every worker.
    assert asyncio.run(fresh.load_authorization_code(client_info, mcp_code)) is None

    # And no code rows linger once exchanged.
    assert asyncio.run(_stored_codes()) == []
