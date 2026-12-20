"""MCP OAuth pending-auth and authorization-code persistence.

The OAuth handshake state must live in the database so that the Google OAuth
callback and the MCP token endpoint can be served by any worker process behind
a load balancer, not only the worker that started the flow.
"""

import time
import base64
import json
from unittest.mock import patch

import httpx
import pytest
import pytest_asyncio
from mcp.server.auth.provider import AuthorizationCode, AuthorizationParams
from mcp.shared.auth import OAuthClientInformationFull
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from reasons_service.db.models import Base, McpAuthCode, McpPendingAuth, User


def _params(state: str = "mcp-client-state") -> AuthorizationParams:
    return AuthorizationParams(
        client_id="mcp-client-1",
        redirect_uri="https://client.example.com/callback",
        redirect_uri_provided_explicitly=True,
        scopes=["reasons:read"],
        state=state,
        code_challenge="s" * 43,
    )


def _client(client_id: str = "mcp-client-1") -> OAuthClientInformationFull:
    return OAuthClientInformationFull(
        client_id=client_id,
        redirect_uris=["https://client.example.com/callback"],
        token_endpoint_auth_method="none",
    )


def _provider():
    from reasons_service.mcp_auth import ReasonsOAuthProvider

    return ReasonsOAuthProvider(
        google_client_id="google-id",
        google_client_secret="google-secret",
        callback_url="https://server.example.com/mcp/oauth/callback",
    )


@pytest_asyncio.fixture
async def db():
    """A throwaway in-memory database patched in as the provider's session.

    Uses StaticPool so every session shares one connection — the schema created
    here is visible to the provider's sessions.
    """
    engine = create_async_engine(
        "sqlite+aiosqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(engine, expire_on_commit=False)

    import reasons_service.db.connection as connection
    import reasons_service.mcp_auth as mcp_auth

    with patch.object(mcp_auth, "async_session", factory), \
         patch.object(connection, "async_session", factory):
        yield factory

    await engine.dispose()


def _state_from_url(url: str) -> str:
    assert "state=" in url
    return url.split("state=")[1].split("&")[0]


@pytest.mark.asyncio
async def test_authorize_persists_pending_auth(db):
    provider = _provider()

    url = await provider.authorize(_client(), _params())
    state = _state_from_url(url)

    async with db() as session:
        row = await session.get(McpPendingAuth, state)
        assert row is not None
        assert row.client_id == "mcp-client-1"
        assert row.params_json["state"] == "mcp-client-state"


@pytest.mark.asyncio
async def test_pop_pending_auth_returns_params_and_deletes_row(db):
    provider = _provider()
    state = _state_from_url(await provider.authorize(_client(), _params()))

    pending = await provider.pop_pending_auth(state)

    assert pending is not None
    assert pending["client_id"] == "mcp-client-1"
    restored = pending["params"]
    assert isinstance(restored, AuthorizationParams)
    assert restored.state == "mcp-client-state"
    assert restored.scopes == ["reasons:read"]
    assert str(restored.redirect_uri) == "https://client.example.com/callback"

    async with db() as session:
        assert await session.get(McpPendingAuth, state) is None


@pytest.mark.asyncio
async def test_pop_pending_auth_unknown_state_returns_none(db):
    assert await _provider().pop_pending_auth("no-such-state") is None


@pytest.mark.asyncio
async def test_pending_auth_is_consumable_by_a_different_worker(db):
    """The callback may be handled by another process — state is in the DB."""
    worker_a = _provider()
    worker_b = _provider()  # separate instance, as another worker would have

    state = _state_from_url(await worker_a.authorize(_client(), _params()))

    pending = await worker_b.pop_pending_auth(state)

    assert pending is not None
    assert pending["client_id"] == "mcp-client-1"


@pytest.mark.asyncio
async def test_pending_auth_is_single_use(db):
    provider = _provider()
    state = _state_from_url(await provider.authorize(_client(), _params()))

    assert await provider.pop_pending_auth(state) is not None
    assert await provider.pop_pending_auth(state) is None


@pytest.mark.asyncio
async def test_authorization_code_round_trip_across_workers(db):
    issuer = _provider()
    exchanger = _provider()  # separate instance, as another worker would have

    await issuer.store_authorization_code(AuthorizationCode(
        code="mcp-code-123",
        client_id="mcp-client-1",
        scopes=["reasons:read"],
        expires_at=time.time() + 600,
        code_challenge="s" * 43,
        redirect_uri="https://client.example.com/callback",
        redirect_uri_provided_explicitly=True,
        subject="alice@example.com",
    ))

    loaded = await exchanger.load_authorization_code(_client(), "mcp-code-123")

    assert loaded is not None
    assert loaded.client_id == "mcp-client-1"
    assert loaded.subject == "alice@example.com"
    assert loaded.scopes == ["reasons:read"]


@pytest.mark.asyncio
async def test_authorization_code_expired_returns_none(db):
    provider = _provider()
    await provider.store_authorization_code(AuthorizationCode(
        code="expired-code",
        client_id="mcp-client-1",
        scopes=["reasons:read"],
        expires_at=time.time() - 1,
        code_challenge="s" * 43,
        redirect_uri="https://client.example.com/callback",
        redirect_uri_provided_explicitly=True,
    ))

    assert await provider.load_authorization_code(_client(), "expired-code") is None


@pytest.mark.asyncio
async def test_authorization_code_wrong_client_returns_none(db):
    provider = _provider()
    await provider.store_authorization_code(AuthorizationCode(
        code="other-client-code",
        client_id="mcp-client-1",
        scopes=["reasons:read"],
        expires_at=time.time() + 600,
        code_challenge="s" * 43,
        redirect_uri="https://client.example.com/callback",
        redirect_uri_provided_explicitly=True,
    ))

    loaded = await provider.load_authorization_code(_client("someone-else"), "other-client-code")
    assert loaded is None


@pytest.mark.asyncio
async def test_exchange_authorization_code_consumes_code(db):
    provider = _provider()
    code = AuthorizationCode(
        code="consumed-code",
        client_id="mcp-client-1",
        scopes=["reasons:read"],
        expires_at=time.time() + 600,
        code_challenge="s" * 43,
        redirect_uri="https://client.example.com/callback",
        redirect_uri_provided_explicitly=True,
        subject="alice@example.com",
    )
    await provider.store_authorization_code(code)

    token = await provider.exchange_authorization_code(_client(), code)

    assert token.access_token
    assert token.refresh_token

    async with db() as session:
        assert await session.get(McpAuthCode, "consumed-code") is None
    assert await provider.load_authorization_code(_client(), "consumed-code") is None


# --- The OAuth callback route ---


def _google_id_token(email: str = "alice@example.com") -> str:
    def b64(obj):
        return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")

    return f"{b64({'alg': 'none'})}.{b64({'email': email, 'email_verified': True})}.sig"


@pytest.mark.asyncio
async def test_google_oauth_callback_completes_across_workers(db, monkeypatch):
    """A callback handled by a different worker still finds the pending auth."""
    import reasons_service.mcp as mcp_module

    if mcp_module._provider is None:
        pytest.skip("MCP auth provider requires Google OAuth credentials")

    provider = mcp_module._provider
    monkeypatch.setattr(provider, "google_client_id", "google-id", raising=False)
    monkeypatch.setattr(provider, "google_client_secret", "google-secret", raising=False)

    async with db() as session:
        session.add(User(email="alice@example.com", role="reader"))
        await session.commit()

    state = _state_from_url(await provider.authorize(_client(), _params()))

    async def fake_post(self, url, **kwargs):
        return httpx.Response(200, json={"id_token": _google_id_token()})

    with patch.object(httpx.AsyncClient, "post", fake_post):
        from starlette.requests import Request

        request = Request({
            "type": "http",
            "method": "GET",
            "path": "/oauth/callback",
            "query_string": f"code=google-code&state={state}".encode(),
            "headers": [(b"host", b"server.example.com")],
        })
        response = await mcp_module.google_oauth_callback(request)

    assert response.status_code == 302, getattr(response, "body", b"")
    location = response.headers["location"]
    assert "code=" in location
    mcp_code = location.split("code=")[1].split("&")[0]

    # The issued code is visible to any worker via the DB
    loaded = await provider.load_authorization_code(_client(), mcp_code)
    assert loaded is not None
    assert loaded.subject == "alice@example.com"

    # The pending auth has been consumed
    assert await provider.pop_pending_auth(state) is None


@pytest.mark.asyncio
async def test_google_oauth_callback_rejects_unknown_state(db):
    import reasons_service.mcp as mcp_module

    if mcp_module._provider is None:
        pytest.skip("MCP auth provider requires Google OAuth credentials")

    from starlette.requests import Request

    request = Request({
        "type": "http",
        "method": "GET",
        "path": "/oauth/callback",
        "query_string": b"code=google-code&state=bogus-state",
        "headers": [(b"host", b"server.example.com")],
    })
    response = await mcp_module.google_oauth_callback(request)

    assert response.status_code == 400
