"""Test that MCP tools forward user identity to the REST API."""

from unittest.mock import MagicMock, patch

import pytest
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.provider import AccessToken
from mcp.shared.exceptions import McpError

from reasons_service.mcp import _headers, _require_scope, SCOPE_READ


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


# --- Scope enforcement (must fail closed) ---


def test_require_scope_raises_when_no_token():
    """No access token in context and no dev-mode opt-in -> rejected."""
    assert auth_context_var.get() is None
    with patch("reasons_service.mcp.settings") as mock_settings:
        mock_settings.mcp_dev_mode = False
        with pytest.raises(McpError):
            _require_scope(SCOPE_READ)


def test_require_scope_allows_missing_token_in_dev_mode():
    """Dev-mode opt-in is the only bypass when no token is present."""
    assert auth_context_var.get() is None
    with patch("reasons_service.mcp.settings") as mock_settings:
        mock_settings.mcp_dev_mode = True
        _require_scope(SCOPE_READ)


def test_require_scope_allows_matching_scope():
    token = AccessToken(
        token="mcp-user-token-abc",
        client_id="test-client",
        scopes=[SCOPE_READ],
        subject="alice@example.com",
    )
    user = MagicMock()
    user.access_token = token
    ctx_token = auth_context_var.set(user)
    try:
        with patch("reasons_service.mcp.settings") as mock_settings:
            mock_settings.mcp_dev_mode = False
            _require_scope(SCOPE_READ)
    finally:
        auth_context_var.reset(ctx_token)


def test_require_scope_raises_on_token_without_scopes():
    """A token with an empty scopes list must not grant every scope."""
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
        with patch("reasons_service.mcp.settings") as mock_settings:
            mock_settings.mcp_dev_mode = False
            with pytest.raises(McpError):
                _require_scope(SCOPE_READ)
    finally:
        auth_context_var.reset(ctx_token)


def test_require_scope_raises_on_insufficient_scope():
    token = AccessToken(
        token="mcp-user-token-abc",
        client_id="test-client",
        scopes=["reasons:read"],
        subject="alice@example.com",
    )
    user = MagicMock()
    user.access_token = token
    ctx_token = auth_context_var.set(user)
    try:
        with patch("reasons_service.mcp.settings") as mock_settings:
            mock_settings.mcp_dev_mode = False
            with pytest.raises(McpError):
                _require_scope("reasons:review")
    finally:
        auth_context_var.reset(ctx_token)
