"""Test that MCP tools forward user identity to the REST API."""

from unittest.mock import MagicMock, patch

import pytest
from mcp.server.auth.middleware.auth_context import auth_context_var
from mcp.server.auth.provider import AccessToken
from mcp.shared.exceptions import McpError

from reasons_service.mcp import SCOPE_PROPOSE, SCOPE_READ, SCOPE_REVIEW, _headers, _require_scope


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


def _set_access_token(scopes):
    """Set an MCP access token in the auth context and return the contextvar token."""
    token = AccessToken(
        token="mcp-user-token-abc",
        client_id="test-client",
        scopes=scopes,
        subject="alice@example.com",
    )
    user = MagicMock()
    user.access_token = token
    return auth_context_var.set(user)


def test_require_scope_allows_matching_scope():
    ctx = _set_access_token([SCOPE_READ])
    try:
        _require_scope(SCOPE_READ)
    finally:
        auth_context_var.reset(ctx)


def test_require_scope_allows_any_of_multiple_required_scopes():
    ctx = _set_access_token([SCOPE_REVIEW])
    try:
        _require_scope(SCOPE_PROPOSE, SCOPE_REVIEW)
    finally:
        auth_context_var.reset(ctx)


def test_require_scope_rejects_token_without_matching_scope():
    ctx = _set_access_token([SCOPE_READ])
    try:
        with pytest.raises(McpError, match="Missing required scope"):
            _require_scope(SCOPE_PROPOSE)
    finally:
        auth_context_var.reset(ctx)


def test_require_scope_rejects_token_with_no_scopes():
    ctx = _set_access_token([])
    try:
        with pytest.raises(McpError, match="Missing required scope"):
            _require_scope(SCOPE_READ)
    finally:
        auth_context_var.reset(ctx)


def test_require_scope_rejects_request_without_access_token():
    # No token has been set in the auth context — the check must fail closed.
    with pytest.raises(McpError, match="Missing required scope"):
        _require_scope(SCOPE_READ)
