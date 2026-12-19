"""Test that MCP tools forward user identity to the REST API."""

from unittest.mock import MagicMock, patch

import pytest
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.provider import AccessToken
from mcp.shared.exceptions import McpError

from reasons_service.mcp import _headers, _require_scope, SCOPE_READ, SCOPE_REVIEW


def _set_access_token(token):
    user = MagicMock()
    user.access_token = token
    return auth_context_var.set(user)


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


def test_headers_raises_when_no_auth():
    """Without an MCP token or configured API key, no request may proceed."""
    with patch("reasons_service.mcp.settings") as mock_settings:
        mock_settings.api_key = ""
        with pytest.raises(McpError):
            _headers()


class TestRequireScope:
    def test_no_token_and_no_api_key_raises(self):
        """Scope enforcement must fail closed when unauthenticated."""
        with patch("reasons_service.mcp.settings") as mock_settings:
            mock_settings.api_key = ""
            with pytest.raises(McpError):
                _require_scope(SCOPE_READ)

    def test_no_token_with_api_key_allowed(self):
        """API-key deployments (MCP OAuth disabled) authenticate at the REST layer."""
        with patch("reasons_service.mcp.settings") as mock_settings:
            mock_settings.api_key = "static-key-123"
            _require_scope(SCOPE_READ)

    def test_empty_scopes_raise(self):
        """An unscoped token grants nothing rather than everything."""
        token = AccessToken(token="t", client_id="c", scopes=[], subject="a@example.com")
        ctx = _set_access_token(token)
        try:
            with pytest.raises(McpError):
                _require_scope(SCOPE_READ)
        finally:
            auth_context_var.reset(ctx)

    def test_wrong_scope_raises(self):
        token = AccessToken(token="t", client_id="c", scopes=["reasons:read"], subject="a@example.com")
        ctx = _set_access_token(token)
        try:
            with pytest.raises(McpError):
                _require_scope(SCOPE_REVIEW)
        finally:
            auth_context_var.reset(ctx)

    def test_matching_scope_passes(self):
        token = AccessToken(token="t", client_id="c", scopes=["reasons:read"], subject="a@example.com")
        ctx = _set_access_token(token)
        try:
            _require_scope(SCOPE_READ)
        finally:
            auth_context_var.reset(ctx)
