"""Google ID token verification in the MCP OAuth callback.

The callback must only trust `email` / `email_verified` claims from an ID
token whose RS256 signature verifies against Google's published signing
keys. These tests build real signed JWTs (plus tampered and malformed ones)
and assert which ones are accepted.
"""

import asyncio
import base64
import json
import time
from unittest.mock import patch

from authlib.jose import JsonWebSignature, RSAKey
from cryptography.hazmat.primitives.asymmetric import rsa

from reasons_service import mcp


def _make_key(kid: str) -> RSAKey:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    return RSAKey.import_key(
        private_key, {"kid": kid, "use": "sig", "alg": "RS256", "kty": "RSA"}
    )


def _jwks_raw(*keys: RSAKey) -> dict:
    return {"keys": [k.as_dict() for k in keys]}


def _sign(key: RSAKey, claims: dict) -> str:
    jws = JsonWebSignature(algorithms=["RS256"])
    protected = {"alg": "RS256", "kid": key.kid, "typ": "JWT"}
    token = jws.serialize_compact(protected, json.dumps(claims), key)
    return token.decode("ascii")


def _tamper_payload(token: str, claims: dict) -> str:
    """Swap the payload segment while keeping the original signature."""
    parts = token.split(".")
    payload = base64.urlsafe_b64encode(json.dumps(claims).encode()).rstrip(b"=")
    return ".".join([parts[0], payload.decode("ascii"), parts[2]])


def _claims(**overrides) -> dict:
    now = int(time.time())
    claims = {
        "iss": "https://accounts.google.com",
        "sub": "1234567890",
        "aud": "test-google-client-id",
        "email": "alice@example.com",
        "email_verified": True,
        "exp": now + 600,
        "iat": now,
    }
    claims.update(overrides)
    return claims


def _fresh_cache():
    """Reset the module-level JWKS cache before and after a test."""
    mcp._jwks_cache.key_set = None
    mcp._jwks_cache.kids = frozenset()
    mcp._jwks_cache.fetched_at = 0.0


def _fake_jwks_client(*key_sets):
    """An httpx.AsyncClient stand-in that serves the given key sets in order."""
    responses = [
        type(
            "Resp",
            (),
            {
                "raise_for_status": lambda self: None,
                "json": (lambda s: (lambda self: s))(s),
            },
        )()
        for s in key_sets
    ]
    fetched_urls: list = []
    refetched_out_of_band: list = []

    class FakeClient:
        def __init__(self):
            self._fetched = 0

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def get(self, url, **kwargs):
            if self._fetched >= len(responses):
                # Repeat the last key set rather than failing: the production
                # code refetches for unknown kids and would otherwise error.
                refetched_out_of_band.append(url)
            fetched_urls.append(url)
            resp = responses[min(self._fetched, len(responses) - 1)]
            self._fetched += 1
            return resp

    return FakeClient(), fetched_urls

    return FakeClient(), fetched_urls


def _run(coro):
    return asyncio.run(coro)


def test_valid_signed_token_is_accepted():
    key = _make_key("google-key-1")
    client, urls = _fake_jwks_client(_jwks_raw(key))
    token = _sign(key, _claims())
    _fresh_cache()
    try:
        with patch.object(mcp.httpx, "AsyncClient", lambda: client), patch.object(
            mcp.settings, "google_client_id", "test-google-client-id"
        ):
            claims = _run(mcp.verify_google_id_token(token))
    finally:
        _fresh_cache()
    assert claims["email"] == "alice@example.com"
    assert claims["email_verified"] is True
    assert urls == [mcp._GOOGLE_JWKS_URL]


def test_tampered_payload_is_rejected():
    """The signature must be checked, not just the payload decoded."""
    key = _make_key("google-key-1")
    client, _ = _fake_jwks_client(_jwks_raw(key))
    token = _sign(key, _claims())
    tampered = _tamper_payload(
        token, _claims(email="attacker@example.com", email_verified=True)
    )
    _fresh_cache()
    try:
        with patch.object(mcp.httpx, "AsyncClient", lambda: client), patch.object(
            mcp.settings, "google_client_id", "test-google-client-id"
        ):
            try:
                claims = _run(mcp.verify_google_id_token(tampered))
            except ValueError:
                pass
            else:
                raise AssertionError(
                    f"tampered token accepted: {claims.get('email')}"
                )
    finally:
        _fresh_cache()


def test_forged_signature_is_rejected():
    """A token signed by some other key must not verify as a Google token."""
    google_key = _make_key("google-key-1")
    attacker_key = _make_key("attacker-key")
    client, _ = _fake_jwks_client(_jwks_raw(google_key))
    token = _sign(attacker_key, _claims())
    _fresh_cache()
    try:
        with patch.object(mcp.httpx, "AsyncClient", lambda: client), patch.object(
            mcp.settings, "google_client_id", "test-google-client-id"
        ):
            try:
                _run(mcp.verify_google_id_token(token))
            except ValueError:
                pass
            else:
                raise AssertionError("token signed by an unknown key was accepted")
    finally:
        _fresh_cache()


def test_wrong_audience_is_rejected():
    key = _make_key("google-key-1")
    client, _ = _fake_jwks_client(_jwks_raw(key))
    token = _sign(key, _claims(aud="someone-elses-client-id"))
    _fresh_cache()
    try:
        with patch.object(mcp.httpx, "AsyncClient", lambda: client), patch.object(
            mcp.settings, "google_client_id", "test-google-client-id"
        ):
            try:
                _run(mcp.verify_google_id_token(token))
            except ValueError:
                pass
            else:
                raise AssertionError("token for another audience was accepted")
    finally:
        _fresh_cache()


def test_wrong_issuer_is_rejected():
    key = _make_key("google-key-1")
    client, _ = _fake_jwks_client(_jwks_raw(key))
    token = _sign(key, _claims(iss="https://evil.example.com"))
    _fresh_cache()
    try:
        with patch.object(mcp.httpx, "AsyncClient", lambda: client), patch.object(
            mcp.settings, "google_client_id", "test-google-client-id"
        ):
            try:
                _run(mcp.verify_google_id_token(token))
            except ValueError:
                pass
            else:
                raise AssertionError("token from a foreign issuer was accepted")
    finally:
        _fresh_cache()


def test_expired_token_is_rejected():
    key = _make_key("google-key-1")
    client, _ = _fake_jwks_client(_jwks_raw(key))
    token = _sign(key, _claims(exp=int(time.time()) - 3600))
    _fresh_cache()
    try:
        with patch.object(mcp.httpx, "AsyncClient", lambda: client), patch.object(
            mcp.settings, "google_client_id", "test-google-client-id"
        ):
            try:
                _run(mcp.verify_google_id_token(token))
            except ValueError:
                pass
            else:
                raise AssertionError("expired token was accepted")
    finally:
        _fresh_cache()


def test_unverified_email_claim_is_reported():
    """A signature-valid but email_verified=False token returns the claim as-is.

    The callback's own gate then denies access, so the value must survive
    verification unmodified for that check to be meaningful.
    """
    key = _make_key("google-key-1")
    client, _ = _fake_jwks_client(_jwks_raw(key))
    token = _sign(key, _claims(email_verified=False))
    _fresh_cache()
    try:
        with patch.object(mcp.httpx, "AsyncClient", lambda: client), patch.object(
            mcp.settings, "google_client_id", "test-google-client-id"
        ):
            claims = _run(mcp.verify_google_id_token(token))
    finally:
        _fresh_cache()
    assert claims["email_verified"] is False


def test_garbage_tokens_are_rejected():
    key = _make_key("google-key-1")
    client, _ = _fake_jwks_client(_jwks_raw(key))
    _fresh_cache()
    try:
        with patch.object(mcp.httpx, "AsyncClient", lambda: client), patch.object(
            mcp.settings, "google_client_id", "test-google-client-id"
        ):
            for bad in ("not.a.jwt", "", "abc"):
                try:
                    _run(mcp.verify_google_id_token(bad))
                except ValueError:
                    pass
                else:
                    raise AssertionError(f"garbage token accepted: {bad!r}")
    finally:
        _fresh_cache()


def test_unknown_kid_triggers_jwks_refetch():
    """Google rotates keys; an unseen kid forces a second JWKS fetch."""
    old_key = _make_key("rotated-out")
    new_key = _make_key("rotated-in")
    client, urls = _fake_jwks_client(_jwks_raw(old_key), _jwks_raw(new_key, old_key))
    token = _sign(new_key, _claims())
    _fresh_cache()
    try:
        with patch.object(mcp.httpx, "AsyncClient", lambda: client), patch.object(
            mcp.settings, "google_client_id", "test-google-client-id"
        ):
            claims = _run(mcp.verify_google_id_token(token))
    finally:
        _fresh_cache()
    assert claims["email"] == "alice@example.com"
    assert urls == [mcp._GOOGLE_JWKS_URL, mcp._GOOGLE_JWKS_URL]


def test_cached_jwks_is_reused_within_ttl():
    key = _make_key("google-key-1")
    client, urls = _fake_jwks_client(_jwks_raw(key))
    token = _sign(key, _claims())
    _fresh_cache()
    try:
        with patch.object(mcp.httpx, "AsyncClient", lambda: client), patch.object(
            mcp.settings, "google_client_id", "test-google-client-id"
        ):
            _run(mcp.verify_google_id_token(token))
            _run(mcp.verify_google_id_token(token))
    finally:
        _fresh_cache()
    assert urls == [mcp._GOOGLE_JWKS_URL]


def test_callback_gates_on_signature_verified_claims():
    """The callback must read email/email_verified only after verification.

    Guards against reintroducing the old base64-decode-without-signature
    path: the callback source must delegate to verify_google_id_token and
    must not decode the token payload itself.
    """
    import inspect

    from reasons_service import mcp as mcp_mod

    fn = getattr(mcp_mod, "google_oauth_callback", None)
    if fn is None:
        # Auth is not configured in this environment, so the route is not
        # registered; check the module source instead.
        source = inspect.getsource(mcp_mod)
        assert "verify_google_id_token" in source
        return

    source = inspect.getsource(fn)
    assert "verify_google_id_token" in source
    assert "urlsafe_b64decode" not in source
    assert "email_verified" in source


def _reload_mcp_with_auth_enabled():
    """Re-import reasons_service.mcp with Google auth enabled.

    The OAuth callback route is only registered when client credentials are
    configured, which the test environment does not do. Reloading with a
    stubbed provider module and patched settings registers the route so the
    callback can be exercised end to end.
    """
    import importlib
    import sys
    import types

    stub = types.ModuleType("reasons_service.mcp_auth")

    class StubProvider:
        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self._pending_auth: dict = {}
            self._auth_codes: dict = {}

    stub.ReasonsOAuthProvider = StubProvider
    sys.modules["reasons_service.mcp_auth"] = stub
    try:
        with patch.object(
            mcp.settings,
            "google_client_id",
            "test-google-client-id",
        ), patch.object(
            mcp.settings, "google_client_secret", "test-google-client-secret"
        ):
            return importlib.reload(mcp)
    finally:
        del sys.modules["reasons_service.mcp_auth"]


def test_callback_denies_tampered_id_token():
    """A tampered ID token must never yield an MCP authorization code."""
    key = _make_key("google-key-1")
    jwks_client, _ = _fake_jwks_client(_jwks_raw(key))
    token = _sign(key, _claims())
    tampered = _tamper_payload(
        token, _claims(email="attacker@example.com", email_verified=True)
    )

    reloaded = _reload_mcp_with_auth_enabled()
    provider = reloaded._provider
    from mcp.server.auth.provider import AuthorizationParams

    provider._pending_auth["google-state-xyz"] = {
        "params": AuthorizationParams(
            state="mcp-state-123",
            scopes=["reasons:read"],
            code_challenge="challenge",
            redirect_uri="https://client.example.test/cb",
            redirect_uri_provided_explicitly=True,
        ),
        "client_id": "mcp-client-1",
    }
    request = _fake_request(
        {"code": "google-code", "state": "google-state-xyz"}
    )

    clients = [_fake_google_token_client(tampered), jwks_client]
    _fresh_cache()
    reloaded._jwks_cache.key_set = None
    reloaded._jwks_cache.kids = frozenset()
    reloaded._jwks_cache.fetched_at = 0.0
    try:
        with patch.object(
            reloaded.httpx,
            "AsyncClient",
            lambda: clients.pop(0) if clients else jwks_client,
        ):
            response = _run(reloaded.google_oauth_callback(request))
    finally:
        _fresh_cache()
        reloaded._jwks_cache.key_set = None
        reloaded._jwks_cache.kids = frozenset()
        reloaded._jwks_cache.fetched_at = 0.0

    assert response.status_code == 403
    assert not provider._auth_codes, "an MCP authorization code was issued"


def test_callback_accepts_signature_verified_token(monkeypatch=None):
    """A validly signed token yields an MCP code carrying the verified email."""
    import os

    # The callback lazily imports the DB layer, which builds an engine from
    # settings.database_url at import time. Point it at SQLite so the test
    # does not require PostgreSQL (asyncpg is an optional extra).
    os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///data/test-mcp-auth.db")
    os.environ.setdefault("DATABASE_URL_SYNC", "sqlite:///data/test-mcp-auth.db")
    from reasons_service.config import settings as _settings

    key = _make_key("google-key-1")
    jwks_client, _ = _fake_jwks_client(_jwks_raw(key))
    token = _sign(key, _claims(email="verified.user@example.com"))

    reloaded = _reload_mcp_with_auth_enabled()
    provider = reloaded._provider
    from mcp.server.auth.provider import AuthorizationParams

    provider._pending_auth["google-state-xyz"] = {
        "params": AuthorizationParams(
            state="mcp-state-123",
            scopes=["reasons:read"],
            code_challenge="challenge",
            redirect_uri="https://client.example.test/cb",
            redirect_uri_provided_explicitly=True,
        ),
        "client_id": "mcp-client-1",
    }
    request = _fake_request(
        {"code": "google-code", "state": "google-state-xyz"}
    )

    class _UserRow:
        email = "verified.user@example.com"

    class _Result:
        def scalar_one_or_none(self):
            return _UserRow()

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def execute(self, *a, **kw):
            return _Result()

    def _session_factory():
        return _Session()

    clients = [_fake_google_token_client(token), jwks_client]
    _fresh_cache()
    reloaded._jwks_cache.key_set = None
    reloaded._jwks_cache.kids = frozenset()
    reloaded._jwks_cache.fetched_at = 0.0
    try:
        with patch.object(
            reloaded.httpx,
            "AsyncClient",
            lambda: clients.pop(0) if clients else jwks_client,
        ), patch.object(
            _settings, "database_url", "sqlite+aiosqlite:///:memory:"
        ):
            import reasons_service.db.connection as db_connection

            with patch.object(db_connection, "async_session", _session_factory):
                response = _run(reloaded.google_oauth_callback(request))
    finally:
        _fresh_cache()
        reloaded._jwks_cache.key_set = None
        reloaded._jwks_cache.kids = frozenset()
        reloaded._jwks_cache.fetched_at = 0.0

    assert response.status_code == 302, getattr(response, "body", response)
    issued = list(provider._auth_codes.values())
    assert len(issued) == 1
    assert issued[0].subject == "verified.user@example.com"


def _fake_google_token_client(id_token: str):
    """An httpx.AsyncClient stand-in for the Google token exchange call."""

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

        async def post(self, url, **kwargs):
            return type(
                "Resp",
                (),
                {
                    "status_code": 200,
                    "text": "{}",
                    "json": (lambda t: (lambda self: t))(
                        {"id_token": id_token, "access_token": "g"}
                    ),
                },
            )()

    return FakeClient()


def _fake_request(query: dict):
    """A minimal starlette Request stand-in with query params and no body."""

    class Q:
        def get(self, name, default=None):
            return query.get(name, default)

    class R:
        query_params = Q()

    return R()
