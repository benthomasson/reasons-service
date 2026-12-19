"""Run the test functions in tests/test_mcp_auth.py and tests/test_mcp_identity.py without pytest.

Minimal pytest-compatible shims (pytest is not installed in this environment).
DATABASE_URL must point at sqlite before any reasons_service.db import.
"""

import os
import sys
import tempfile
import traceback

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///:memory:")
os.environ.setdefault("DATABASE_URL_SYNC", "sqlite:///:memory:")


class _Raises:
    def __init__(self, exc):
        self.exc = exc

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        assert exc_type is not None and issubclass(exc_type, self.exc), (
            f"expected {self.exc.__name__}, got {exc_type!r}"
        )
        self.value = exc
        return True


class _MonkeyPatch:
    def __init__(self):
        self._undo = []

    def setattr(self, target, value):
        import importlib

        module_name, attr = target.rsplit(".", 1)
        mod = sys.modules[module_name] if module_name in sys.modules else importlib.import_module(module_name)
        self._undo.append((mod, attr, getattr(mod, attr)))
        setattr(mod, attr, value)

    def undo(self):
        for mod, attr, old in reversed(self._undo):
            setattr(mod, attr, old)
        self._undo = []


def main():
    failures = 0

    # ---- tests/test_mcp_identity.py ----
    print("=== tests/test_mcp_identity.py ===")
    from unittest.mock import MagicMock, patch

    from mcp.server.auth.middleware.auth_context import auth_context_var
    from mcp.server.auth.provider import AccessToken

    import reasons_service.mcp as m

    def _set_access_token(token):
        user = MagicMock()
        user.access_token = token
        return auth_context_var.set(user)

    def run(name, fn):
        nonlocal failures
        try:
            fn()
            print(f"PASS {name}")
        except Exception:
            traceback.print_exc()
            failures += 1

    def t_headers_uses_mcp_access_token_when_present():
        tok = AccessToken(token="mcp-user-token-abc", client_id="test-client", scopes=[], subject="alice@example.com")
        ctx = _set_access_token(tok)
        try:
            assert m._headers() == {"Authorization": "Bearer mcp-user-token-abc"}
        finally:
            auth_context_var.reset(ctx)

    run("test_headers_uses_mcp_access_token_when_present", t_headers_uses_mcp_access_token_when_present)

    def t_headers_falls_back_to_api_key():
        with patch("reasons_service.mcp.settings") as s:
            s.api_key = "static-key-123"
            assert m._headers() == {"Authorization": "Bearer static-key-123"}

    run("test_headers_falls_back_to_api_key_when_no_mcp_context", t_headers_falls_back_to_api_key)

    def t_headers_raises_when_no_auth():
        with patch("reasons_service.mcp.settings") as s:
            s.api_key = ""
            with _Raises(m.McpError):
                m._headers()

    run("test_headers_raises_when_no_auth", t_headers_raises_when_no_auth)

    def t_scope_no_token_no_key():
        with patch("reasons_service.mcp.settings") as s:
            s.api_key = ""
            with _Raises(m.McpError):
                m._require_scope(m.SCOPE_READ)

    run("TestRequireScope.test_no_token_and_no_api_key_raises", t_scope_no_token_no_key)

    def t_scope_no_token_with_key():
        with patch("reasons_service.mcp.settings") as s:
            s.api_key = "static-key-123"
            m._require_scope(m.SCOPE_READ)

    run("TestRequireScope.test_no_token_with_api_key_allowed", t_scope_no_token_with_key)

    def t_scope_empty():
        tok = AccessToken(token="t", client_id="c", scopes=[], subject="a@example.com")
        ctx = _set_access_token(tok)
        try:
            with _Raises(m.McpError):
                m._require_scope(m.SCOPE_READ)
        finally:
            auth_context_var.reset(ctx)

    run("TestRequireScope.test_empty_scopes_raise", t_scope_empty)

    def t_scope_wrong():
        tok = AccessToken(token="t", client_id="c", scopes=["reasons:read"], subject="a@example.com")
        ctx = _set_access_token(tok)
        try:
            with _Raises(m.McpError):
                m._require_scope(m.SCOPE_REVIEW)
        finally:
            auth_context_var.reset(ctx)

    run("TestRequireScope.test_wrong_scope_raises", t_scope_wrong)

    def t_scope_match():
        tok = AccessToken(token="t", client_id="c", scopes=["reasons:read"], subject="a@example.com")
        ctx = _set_access_token(tok)
        try:
            m._require_scope(m.SCOPE_READ)
        finally:
            auth_context_var.reset(ctx)

    run("TestRequireScope.test_matching_scope_passes", t_scope_match)

    # ---- tests/test_mcp_auth.py ----
    print("\n=== tests/test_mcp_auth.py ===")
    import asyncio

    from mcp.server.auth.provider import AuthorizationCode
    from mcp.shared.auth import OAuthClientInformationFull
    from sqlalchemy import select
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    import reasons_service.db.models as db_models
    import reasons_service.mcp_auth as mcp_auth

    class _TestDb:
        def __init__(self, db_url):
            self._loop = asyncio.new_event_loop()

            async def _create():
                engine = create_async_engine(db_url)
                async with engine.begin() as conn:
                    await conn.run_sync(db_models.Base.metadata.create_all)
                return engine

            self._engine = self._loop.run_until_complete(_create())
            self.session_factory = async_sessionmaker(self._engine, expire_on_commit=False)

        def run(self, coro):
            return self._loop.run_until_complete(coro)

        async def all_client_ids(self):
            async with self.session_factory() as session:
                rows = await session.execute(select(db_models.McpClient.client_id))
                return sorted(r[0] for r in rows.all())

        def close(self):
            self._loop.run_until_complete(self._engine.dispose())
            self._loop.close()

    def make_provider_db(dirname):
        test_db = _TestDb(f"sqlite+aiosqlite:///{tmpdir}/{dirname}.db")
        monkeypatch.setattr("reasons_service.mcp_auth.async_session", test_db.session_factory)
        prov = mcp_auth.ReasonsOAuthProvider("gid", "gsec", "http://cb")
        return prov, test_db

    def _client_info():
        return OAuthClientInformationFull(
            client_id="test-client",
            redirect_uris=["https://example.com/callback"],
            token_endpoint_auth_method="none",
        )

    def _auth_code(code, scopes):
        return AuthorizationCode(
            code=code,
            scopes=scopes,
            expires_at=9999999999.0,
            client_id="test-client",
            code_challenge="challenge",
            redirect_uri="https://example.com/callback",
            redirect_uri_provided_explicitly=True,
            subject="user@example.com",
        )

    tmpdir = tempfile.mkdtemp(prefix="mcp_auth_tests_")
    monkeypatch = _MonkeyPatch()

    def t_validate_empty():
        with _Raises(mcp_auth.TokenError) as ri:
            mcp_auth.ReasonsOAuthProvider._validate_scopes([])
        assert ri.value.error == "invalid_scope"

    run("test_validate_scopes_rejects_empty_scope_list", t_validate_empty)

    def t_validate_unknown():
        with _Raises(mcp_auth.TokenError) as ri:
            mcp_auth.ReasonsOAuthProvider._validate_scopes(["bogus:scope"])
        assert ri.value.error == "invalid_scope"

    run("test_validate_scopes_rejects_unknown_scopes", t_validate_unknown)

    def t_validate_normalizes():
        assert mcp_auth.ReasonsOAuthProvider._validate_scopes(
            ["reasons:review", "reasons:read", "reasons:read"]
        ) == ["reasons:read", "reasons:review"]

    run("test_validate_scopes_normalizes_valid_scopes", t_validate_normalizes)

    def t_no_auto_register():
        prov, test_db = make_provider_db("no_auto_reg")
        try:
            client = test_db.run(prov.get_client("never-registered-client"))
            assert client is None
            assert test_db.run(test_db.all_client_ids()) == []
        finally:
            monkeypatch.undo()
            test_db.close()

    run("test_get_client_does_not_auto_register_unknown_client", t_no_auto_register)

    def t_registered_client():
        prov, test_db = make_provider_db("registered")
        try:
            test_db.run(prov.register_client(_client_info()))
            client = test_db.run(prov.get_client("test-client"))
            assert client is not None and client.client_id == "test-client"
            assert test_db.run(test_db.all_client_ids()) == ["test-client"]
        finally:
            monkeypatch.undo()
            test_db.close()

    run("test_get_client_returns_registered_client", t_registered_client)

    def t_redirect_uri_strict():
        from mcp.shared.auth import InvalidRedirectUriError
        from pydantic import AnyUrl

        prov, test_db = make_provider_db("redirect_uri")
        try:
            test_db.run(prov.register_client(_client_info()))
            client = test_db.run(prov.get_client("test-client"))
            assert client is not None
            with _Raises(InvalidRedirectUriError):
                client.validate_redirect_uri(AnyUrl("https://attacker.example.com/callback"))
            accepted = client.validate_redirect_uri(AnyUrl("https://example.com/callback"))
            assert str(accepted) == "https://example.com/callback"
        finally:
            monkeypatch.undo()
            test_db.close()

    run("test_stored_client_validates_redirect_uri_strictly", t_redirect_uri_strict)

    def t_legacy_open_rows():
        from mcp.shared.auth import InvalidRedirectUriError
        from pydantic import AnyUrl

        prov, test_db = make_provider_db("legacy_open")
        try:
            test_db.run(prov.register_client(_client_info()))

            async def _flip():
                async with test_db.session_factory() as session:
                    row = await session.get(db_models.McpClient, "test-client")
                    row.is_open = True
                    await session.commit()

            test_db.run(_flip())
            client = test_db.run(prov.get_client("test-client"))
            assert client is not None
            with _Raises(InvalidRedirectUriError):
                client.validate_redirect_uri(AnyUrl("https://attacker.example.com/callback"))
        finally:
            monkeypatch.undo()
            test_db.close()

    run("test_legacy_open_client_rows_are_not_honored", t_legacy_open_rows)

    def t_exchange_empty_scopes():
        prov, test_db = make_provider_db("empty_scopes")
        try:
            prov._auth_codes["empty-scope-code"] = _auth_code("empty-scope-code", [])
            with _Raises(mcp_auth.TokenError) as ri:
                test_db.run(prov.exchange_authorization_code(_client_info(), _auth_code("empty-scope-code", [])))
            assert ri.value.error == "invalid_scope"
        finally:
            monkeypatch.undo()
            test_db.close()

    run("test_exchange_authorization_code_rejects_empty_scopes", t_exchange_empty_scopes)

    def t_refresh_empty_scopes():
        prov, test_db = make_provider_db("empty_refresh")
        try:
            refresh = mcp_auth.RefreshToken(
                token="empty-scope-refresh",
                client_id="test-client",
                scopes=[],
                subject="user@example.com",
            )
            with _Raises(mcp_auth.TokenError) as ri:
                test_db.run(prov.exchange_refresh_token(_client_info(), refresh, []))
            assert ri.value.error == "invalid_scope"
        finally:
            monkeypatch.undo()
            test_db.close()

    run("test_exchange_refresh_token_rejects_empty_scopes", t_refresh_empty_scopes)

    def t_happy_path():
        prov, test_db = make_provider_db("happy_path")
        try:
            prov._auth_codes["scoped-code"] = _auth_code("scoped-code", ["reasons:read"])
            token = test_db.run(
                prov.exchange_authorization_code(_client_info(), _auth_code("scoped-code", ["reasons:read"]))
            )
            assert token.access_token and token.refresh_token
            loaded = test_db.run(prov.load_access_token(token.access_token))
            assert loaded is not None and loaded.scopes == ["reasons:read"]
            refresh = test_db.run(prov.load_refresh_token(_client_info(), token.refresh_token))
            assert refresh is not None and refresh.scopes == ["reasons:read"]
            refreshed = test_db.run(prov.exchange_refresh_token(_client_info(), refresh, ["reasons:read"]))
            assert refreshed.access_token
        finally:
            monkeypatch.undo()
            test_db.close()

    run("test_exchange_authorization_code_issues_scoped_tokens", t_happy_path)

    print()
    if failures:
        print(f"{failures} FAILURES")
        return 1
    print("ALL TESTS PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
