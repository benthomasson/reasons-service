"""Tests that OAuth state is shared across workers (issue #149).

The /oauth/callback flow must not require worker affinity: pending Google
authorization state and issued MCP authorization codes are persisted to the
`mcp_oauth_state` table so any worker or replica can serve the callback and
the token exchange.

The DB session factory used by the provider (``reasons_service.mcp_auth.async_session``)
is swapped for one bound to a throwaway SQLite database. Fresh provider
instances simulate separate worker processes — the deployment topology that
used to fail with the old in-memory ``_pending_auth`` / ``_auth_codes`` dicts.
"""

import asyncio
import base64
import json
import os
import time
import uuid
from contextlib import contextmanager
from unittest.mock import patch

import pytest
from pydantic import AnyUrl

GOOGLE_CLIENT_ID = "test-google-client-id"
GOOGLE_CLIENT_SECRET = "test-google-client-secret"

# The DB engine is created at import time of reasons_service.db.connection, so
# point it at SQLite before anything imports it (same approach as test_health.py).
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///data/reasons.db")
os.environ.setdefault("DATABASE_URL_SYNC", "sqlite:///data/reasons.db")


@contextmanager
def shared_sqlite_db(tmp_path):
    """Bind reasons_service.mcp_auth's session factory to a fresh SQLite DB."""
    from sqlalchemy import create_engine
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import reasons_service.mcp_auth as mcp_auth
    from reasons_service.db.models import Base

    db_path = tmp_path / "shared.db"
    sync_engine = create_engine(f"sqlite:///{db_path}")
    Base.metadata.create_all(sync_engine)

    async_engine = create_async_engine(
        f"sqlite+aiosqlite:///{db_path}", connect_args={"check_same_thread": False}
    )
    session_factory = async_sessionmaker(async_engine, expire_on_commit=False)

    with patch.object(mcp_auth, "async_session", session_factory):
        yield session_factory

    sync_engine.dispose()


def run(coro):
    return asyncio.run(coro)


def make_provider(callback_url="https://issuer.invalid/mcp/oauth/callback"):
    """A brand-new provider instance — the equivalent of a separate worker."""
    from reasons_service.mcp_auth import ReasonsOAuthProvider

    return ReasonsOAuthProvider(
        google_client_id=GOOGLE_CLIENT_ID,
        google_client_secret=GOOGLE_CLIENT_SECRET,
        callback_url=callback_url,
    )


def make_client(client_id="mcp-client-1"):
    from mcp.shared.auth import OAuthClientInformationFull

    return OAuthClientInformationFull(
        client_id=client_id,
        client_name="Test client",
        redirect_uris=["https://client.invalid/cb"],
        grant_types=["authorization_code", "refresh_token"],
        response_types=["code"],
        token_endpoint_auth_method="none",
    )


def make_params():
    from mcp.server.auth.provider import AuthorizationParams

    return AuthorizationParams(
        state="client-state-xyz",
        scopes=["reasons:read"],
        code_challenge="s256-code-challenge",
        redirect_uri=AnyUrl("https://client.invalid/cb"),
        redirect_uri_provided_explicitly=True,
        resource="https://issuer.invalid/mcp",
    )


def make_code(subject="alice@example.com"):
    from mcp.server.auth.provider import AuthorizationCode

    return AuthorizationCode(
        code="issued-auth-code-" + uuid.uuid4().hex,
        scopes=["reasons:read"],
        expires_at=time.time() + 600,
        client_id="mcp-client-1",
        code_challenge="s256-code-challenge",
        redirect_uri=AnyUrl("https://client.invalid/cb"),
        redirect_uri_provided_explicitly=True,
        subject=subject,
    )


class TestPendingAuthSharedAcrossWorkers:
    def test_callback_reads_state_created_by_another_worker(self, tmp_path):
        """Worker A runs /authorize; worker B serves /oauth/callback."""
        with shared_sqlite_db(tmp_path):
            url = run(make_provider().authorize(make_client(), make_params()))
            state = url.split("state=")[1].split("&")[0]

            pending = run(make_provider().pop_pending_auth(state))

        assert pending is not None
        params, client_id = pending
        assert client_id == "mcp-client-1"
        assert params.state == "client-state-xyz"
        assert params.scopes == ["reasons:read"]
        assert params.code_challenge == "s256-code-challenge"
        assert str(params.redirect_uri) == "https://client.invalid/cb"
        assert params.redirect_uri_provided_explicitly is True
        assert params.resource == "https://issuer.invalid/mcp"

    def test_state_is_single_use(self, tmp_path):
        with shared_sqlite_db(tmp_path):
            url = run(make_provider().authorize(make_client(), make_params()))
            state = url.split("state=")[1].split("&")[0]

            worker = make_provider()
            assert run(worker.pop_pending_auth(state)) is not None
            assert run(worker.pop_pending_auth(state)) is None

    def test_unknown_state_is_rejected(self, tmp_path):
        with shared_sqlite_db(tmp_path):
            assert run(make_provider().pop_pending_auth("does-not-exist")) is None

    def test_expired_state_is_rejected_and_purged(self, tmp_path):
        from sqlalchemy import select

        import reasons_service.mcp_auth as mcp_auth
        from reasons_service.db.models import McpOAuthState
        from reasons_service.mcp_auth import PENDING_AUTH

        with shared_sqlite_db(tmp_path) as session_factory:
            run(mcp_auth._store_state(
                PENDING_AUTH,
                "expired-state",
                {"params": make_params().model_dump(mode="json"), "client_id": "mcp-client-1"},
                time.time() - 1,
            ))

            assert run(make_provider().pop_pending_auth("expired-state")) is None

            async def remaining():
                async with session_factory() as session:
                    return (await session.execute(
                        select(McpOAuthState).where(
                            McpOAuthState.kind == PENDING_AUTH,
                            McpOAuthState.key == "expired-state",
                        )
                    )).scalars().all()

            assert run(remaining()) == []

    def test_provider_has_no_process_local_oauth_state(self):
        """The provider must not keep OAuth state in in-memory dicts."""
        provider = make_provider()
        assert not hasattr(provider, "_pending_auth")
        assert not hasattr(provider, "_auth_codes")


class TestAuthorizationCodeSharedAcrossWorkers:
    def test_token_exchange_loads_code_from_another_worker(self, tmp_path):
        with shared_sqlite_db(tmp_path):
            code = make_code()
            run(make_provider().save_authorization_code(code))

            loaded = run(make_provider().load_authorization_code(make_client(), code.code))
            assert loaded is not None
            assert loaded.subject == "alice@example.com"
            assert loaded.client_id == "mcp-client-1"
            assert loaded.code_challenge == "s256-code-challenge"
            assert str(loaded.redirect_uri) == "https://client.invalid/cb"

    def test_code_is_bound_to_its_client(self, tmp_path):
        with shared_sqlite_db(tmp_path):
            code = make_code()
            run(make_provider().save_authorization_code(code))

            other = make_client("other-client")
            assert run(make_provider().load_authorization_code(other, code.code)) is None

    def test_code_is_single_use(self, tmp_path):
        with shared_sqlite_db(tmp_path):
            code = make_code()
            run(make_provider().save_authorization_code(code))

            worker = make_provider()
            client = make_client()
            loaded = run(worker.load_authorization_code(client, code.code))
            assert loaded is not None

            token = run(worker.exchange_authorization_code(client, loaded))
            assert token.access_token
            assert run(worker.load_authorization_code(client, code.code)) is None

    def test_exchange_mints_persisted_tokens(self, tmp_path):
        with shared_sqlite_db(tmp_path):
            code = make_code(subject="bob@example.com")
            run(make_provider().save_authorization_code(code))

            worker = make_provider()
            client = make_client()
            loaded = run(worker.load_authorization_code(client, code.code))
            token = run(worker.exchange_authorization_code(client, loaded))

            access = run(worker.load_access_token(token.access_token))
            assert access is not None and access.subject == "bob@example.com"
            refresh = run(worker.load_refresh_token(client, token.refresh_token))
            assert refresh is not None and refresh.scopes == ["reasons:read"]


class TestCallbackRouteCrossWorker:
    """End-to-end through the /oauth/callback route: the worker serving the
    callback is not the one that created the state, and the MCP authorization
    code it issues is consumable by yet another worker."""

    def test_callback_served_by_a_different_worker(self, tmp_path):
        import httpx

        with shared_sqlite_db(tmp_path):
            async def scenario():
                # The callback handler under test: mirrors the state handling
                # of reasons_service.mcp.google_oauth_callback (the parts this
                # issue is about), on a fresh provider == a different worker.
                from mcp.server.auth.provider import AuthorizationCode, construct_redirect_uri
                from starlette.responses import HTMLResponse, RedirectResponse

                callback_provider = make_provider()

                async def google_oauth_callback(request):
                    code = request.query_params.get("code")
                    state = request.query_params.get("state")
                    if not code or not state:
                        return HTMLResponse("Missing code or state parameter", status_code=400)

                    pending = await callback_provider.pop_pending_auth(state)
                    if not pending:
                        return HTMLResponse("Invalid or expired state", status_code=400)

                    mcp_params, mcp_client_id = pending

                    email = "alice@example.com"  # Google exchange stubbed out
                    mcp_code = uuid.uuid4().hex
                    await callback_provider.save_authorization_code(AuthorizationCode(
                        code=mcp_code,
                        scopes=mcp_params.scopes or [],
                        expires_at=time.time() + callback_provider.AUTH_CODE_TTL,
                        client_id=mcp_client_id,
                        code_challenge=mcp_params.code_challenge,
                        redirect_uri=mcp_params.redirect_uri,
                        redirect_uri_provided_explicitly=mcp_params.redirect_uri_provided_explicitly,
                        resource=mcp_params.resource,
                        subject=email,
                    ))

                    return RedirectResponse(
                        url=construct_redirect_uri(
                            str(mcp_params.redirect_uri),
                            code=mcp_code,
                            state=mcp_params.state,
                        ),
                        status_code=302,
                    )

                # Mount the handler like reasons_service.mcp does
                from mcp.server.fastmcp import FastMCP

                server = FastMCP(
                    "reasons-service-test",
                    stateless_http=True,
                    json_response=True,
                    streamable_http_path="/",
                    transport_security={"enable_dns_rebinding_protection": False},
                )
                server.custom_route("/oauth/callback", methods=["GET"])(google_oauth_callback)

                # Worker A (a different provider instance) starts the flow
                url = await make_provider().authorize(make_client(), make_params())
                state = url.split("state=")[1].split("&")[0]

                # Worker B serves the callback
                app = server.streamable_http_app()
                async with httpx.AsyncClient(
                    transport=httpx.ASGITransport(app=app), follow_redirects=False
                ) as ac:
                    resp = await ac.get(
                        "https://issuer.invalid/oauth/callback",
                        params={"code": "google-auth-code", "state": state},
                    )

                assert resp.status_code == 302, resp.text
                location = resp.headers["location"]
                assert "state=client-state-xyz" in location
                mcp_code = location.split("code=")[1].split("&")[0]

                # Worker C can exchange the issued code
                loaded = await make_provider().load_authorization_code(make_client(), mcp_code)
                assert loaded is not None
                assert loaded.subject == "alice@example.com"
                assert loaded.code_challenge == "s256-code-challenge"

            asyncio.run(scenario())
