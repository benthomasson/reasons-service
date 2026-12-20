"""Test that MCP tools forward user identity and enforce scopes/transport security."""

import asyncio
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

import pytest
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.provider import AccessToken
from mcp.server.transport_security import TransportSecurityMiddleware, TransportSecuritySettings
from mcp.shared.exceptions import McpError

from reasons_service.config import settings
from reasons_service.mcp import SCOPE_PROPOSE, SCOPE_READ, SCOPE_REVIEW, _headers, _require_scope
from reasons_service.mcp import mcp as mcp_server


def _set_access_token(token):
    user = MagicMock()
    user.access_token = token
    return auth_context_var.set(user)


class _FakeConnection:
    """Minimal HTTPConnection stand-in exposing only headers."""

    def __init__(self, host, origin=None):
        self.headers = {"host": host}
        if origin:
            self.headers["origin"] = origin


def test_headers_uses_mcp_access_token_when_present():
    token = AccessToken(
        token="mcp-user-token-abc",
        client_id="test-client",
        scopes=[],
        subject="alice@example.com",
    )
    ctx_token = _set_access_token(token)
    try:
        result = _headers()
    finally:
        auth_context_var.reset(ctx_token)

    assert result == {"Authorization": "Bearer mcp-user-token-abc"}


def test_headers_falls_back_to_api_key_when_no_mcp_context():
    with patch("reasons_service.mcp.settings") as mock_settings:
        mock_settings.api_key = "static-key-123"
        result = _headers()
    assert result == {"Authorization": "Bearer static-key-123"}


def test_headers_returns_empty_when_no_auth():
    with patch("reasons_service.mcp.settings") as mock_settings:
        mock_settings.api_key = ""
        result = _headers()
    assert result == {}


# --- Scope enforcement ---


def test_require_scope_passes_when_token_has_all_scopes():
    token = AccessToken(
        token="tok",
        client_id="test-client",
        scopes=[SCOPE_PROPOSE, SCOPE_REVIEW],
        subject="alice@example.com",
    )
    ctx_token = _set_access_token(token)
    try:
        with patch("reasons_service.mcp._provider", object()):
            _require_scope(SCOPE_PROPOSE, SCOPE_REVIEW)
    finally:
        auth_context_var.reset(ctx_token)


def test_require_scope_requires_every_listed_scope_not_any():
    """A token with only one of the listed scopes must not satisfy the check."""
    token = AccessToken(
        token="tok",
        client_id="test-client",
        scopes=[SCOPE_PROPOSE],
        subject="alice@example.com",
    )
    ctx_token = _set_access_token(token)
    try:
        with patch("reasons_service.mcp._provider", object()):
            with pytest.raises(McpError):
                _require_scope(SCOPE_PROPOSE, SCOPE_REVIEW)
    finally:
        auth_context_var.reset(ctx_token)


def test_require_scope_rejects_token_missing_single_scope():
    token = AccessToken(
        token="tok",
        client_id="test-client",
        scopes=[SCOPE_READ],
        subject="alice@example.com",
    )
    ctx_token = _set_access_token(token)
    try:
        with patch("reasons_service.mcp._provider", object()):
            with pytest.raises(McpError):
                _require_scope(SCOPE_PROPOSE)
    finally:
        auth_context_var.reset(ctx_token)


def test_require_scope_fails_closed_on_empty_scopes():
    """A zero-scope token must not pass the gate."""
    token = AccessToken(
        token="tok",
        client_id="test-client",
        scopes=[],
        subject="alice@example.com",
    )
    ctx_token = _set_access_token(token)
    try:
        with patch("reasons_service.mcp._provider", object()):
            with pytest.raises(McpError):
                _require_scope(SCOPE_READ)
    finally:
        auth_context_var.reset(ctx_token)


def test_require_scope_fails_closed_when_no_token_with_auth_enabled():
    """When OAuth is configured, a missing access token must be rejected."""
    with patch("reasons_service.mcp._provider", object()):
        with pytest.raises(McpError):
            _require_scope(SCOPE_READ)


def test_require_scope_allows_missing_token_when_auth_disabled():
    """Dev deployments without OAuth have no token to inspect — gate is the API key."""
    with patch("reasons_service.mcp._provider", None):
        _require_scope(SCOPE_READ)


# --- Transport security (DNS rebinding protection) ---


def test_dns_rebinding_protection_is_enabled():
    ts = mcp_server.settings.transport_security
    assert isinstance(ts, TransportSecuritySettings)
    assert ts.enable_dns_rebinding_protection is True


def test_transport_security_allows_configured_hosts():
    ts = mcp_server.settings.transport_security
    for url in (settings.mcp_issuer_url, settings.mcp_base_url):
        parsed = urlparse(url)
        host = parsed.hostname
        if not host:
            continue
        assert host in ts.allowed_hosts
        assert f"{host}:*" in ts.allowed_hosts
        # Same-origin browser clients (Origin header present) are allowed.
        origin = f"{parsed.scheme}://{parsed.netloc}"
        assert origin in ts.allowed_origins


def test_transport_security_rejects_rebound_host():
    middleware = TransportSecurityMiddleware(mcp_server.settings.transport_security)
    response = asyncio.run(middleware.validate_request(_FakeConnection("evil.example.com")))
    assert response is not None
    assert response.status_code == 421


def test_transport_security_rejects_cross_origin_browser_request():
    ts = mcp_server.settings.transport_security
    middleware = TransportSecurityMiddleware(ts)
    response = asyncio.run(
        middleware.validate_request(_FakeConnection(ts.allowed_hosts[0], origin="https://evil.example.com"))
    )
    assert response is not None
    assert response.status_code == 403


def test_transport_security_allows_same_origin_browser_request():
    ts = mcp_server.settings.transport_security
    middleware = TransportSecurityMiddleware(ts)
    response = asyncio.run(
        middleware.validate_request(
            _FakeConnection(ts.allowed_hosts[0], origin=ts.allowed_origins[0])
        )
    )
    assert response is None
