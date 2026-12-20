"""Test that MCP tools forward user identity — and tenant context — to the REST API."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.provider import AccessToken

from reasons_service.mcp import _headers, _tenant_for_subject


def run(coro):
    return asyncio.run(coro)


def _session_ctx(session):
    """Build the `async with async_session() as session` mock object."""
    ctx = MagicMock()
    ctx.__aenter__.return_value = session
    ctx.__aexit__.return_value = None
    return ctx


def _session(result):
    session = MagicMock()
    session.execute = AsyncMock(return_value=result)
    return session


def _result(value):
    result = MagicMock()
    result.scalar_one_or_none.return_value = value
    return result


def test_headers_uses_mcp_access_token_when_present():
    token = AccessToken(
        token="mcp-user-token-abc",
        client_id="test-client",
        scopes=[],
        subject="alice@example.com",
    )
    user = MagicMock()
    user.access_token = token
    ctx_token = auth_context_var.set(user)
    try:
        with patch("reasons_service.mcp._tenant_for_subject") as tenant_lookup:
            tenant_lookup.return_value = ""
            result = run(_headers())
    finally:
        auth_context_var.reset(ctx_token)

    assert result == {"Authorization": "Bearer mcp-user-token-abc"}
    tenant_lookup.assert_awaited_once_with("alice@example.com")


def test_headers_forwards_tenant_id_for_tenant_bound_subject():
    tenant_id = "personal-alice_at_example-com"
    token = AccessToken(
        token="mcp-user-token-abc",
        client_id="test-client",
        scopes=[],
        subject="alice@example.com",
    )
    user = MagicMock()
    user.access_token = token
    ctx_token = auth_context_var.set(user)
    try:
        with patch("reasons_service.mcp._tenant_for_subject") as tenant_lookup:
            tenant_lookup.return_value = tenant_id
            result = run(_headers())
    finally:
        auth_context_var.reset(ctx_token)

    assert result == {
        "Authorization": "Bearer mcp-user-token-abc",
        "X-Tenant-ID": tenant_id,
    }
    tenant_lookup.assert_awaited_once_with("alice@example.com")


def test_headers_falls_back_to_api_key_when_no_mcp_context():
    with patch("reasons_service.mcp.settings") as mock_settings:
        mock_settings.api_key = "static-key-123"
        result = run(_headers())
    assert result == {"Authorization": "Bearer static-key-123"}


def test_headers_returns_empty_when_no_auth():
    with patch("reasons_service.mcp.settings") as mock_settings:
        mock_settings.api_key = ""
        result = run(_headers())
    assert result == {}


# --- Tenant resolution from the MCP access-token subject ---


def test_tenant_for_subject_returns_users_tenant():
    from reasons_service.auth import _personal_tenant_slug

    expected = _personal_tenant_slug("alice@example.com")
    with patch(
        "reasons_service.db.connection.async_session",
        return_value=_session_ctx(_session(_result(expected))),
    ):
        tenant = run(_tenant_for_subject("alice@example.com"))

    assert tenant == expected


def test_tenant_for_subject_empty_for_unknown_user():
    with patch(
        "reasons_service.db.connection.async_session",
        return_value=_session_ctx(_session(_result(None))),
    ):
        tenant = run(_tenant_for_subject("nobody@example.com"))

    assert tenant == ""


def test_tenant_for_subject_empty_when_user_has_no_tenant():
    with patch(
        "reasons_service.db.connection.async_session",
        return_value=_session_ctx(_session(_result(""))),
    ):
        tenant = run(_tenant_for_subject("orphan@example.com"))

    assert tenant == ""


def test_tenant_for_subject_survives_db_errors():
    boom = MagicMock()
    boom.__aenter__.side_effect = RuntimeError("db down")
    boom.__aexit__.return_value = None

    with patch("reasons_service.db.connection.async_session", return_value=boom):
        tenant = run(_tenant_for_subject("alice@example.com"))

    assert tenant == ""
