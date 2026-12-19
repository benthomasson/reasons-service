"""Test that MCP transport security (DNS rebinding protection) is configured."""

import asyncio
from unittest.mock import patch

import pytest
from mcp.server.transport_security import TransportSecurityMiddleware

from reasons_service import mcp as mcp_module
from reasons_service.mcp import _transport_security_settings


def test_dns_rebinding_protection_is_enabled():
    ts = _transport_security_settings()
    assert ts.enable_dns_rebinding_protection is True


def test_issuer_origin_is_allowed_by_default():
    ts = _transport_security_settings()
    assert "https://reasons.reasonsforge.com" in ts.allowed_origins
    assert "reasons.reasonsforge.com" in ts.allowed_hosts


def test_local_development_origins_are_allowed():
    ts = _transport_security_settings()
    for origin in ("http://localhost:*", "http://127.0.0.1:*", "http://[::1]:*"):
        assert origin in ts.allowed_origins
    for host in ("localhost:*", "127.0.0.1:*", "[::1]:*"):
        assert host in ts.allowed_hosts


def test_configured_extra_origins_are_allowed():
    with patch.object(
        mcp_module.settings,
        "mcp_allowed_origins",
        "https://chat.example.com, https://app.example.com",
    ):
        ts = _transport_security_settings()
    assert "https://chat.example.com" in ts.allowed_origins
    assert "https://app.example.com" in ts.allowed_origins


def test_configured_origins_are_trimmed():
    with patch.object(mcp_module.settings, "mcp_allowed_origins", " https://chat.example.com , "):
        ts = _transport_security_settings()
    assert "https://chat.example.com" in ts.allowed_origins
    assert "" not in ts.allowed_origins


def test_mcp_server_uses_protected_transport_settings():
    """The mounted FastMCP app must not disable DNS rebinding protection."""
    assert mcp_module.mcp.settings.transport_security is not None
    assert mcp_module.mcp.settings.transport_security.enable_dns_rebinding_protection is True
    assert mcp_module.mcp.settings.transport_security.allowed_origins
    assert mcp_module.mcp.settings.transport_security.allowed_hosts


# --- Middleware behavior: valid requests pass, cross-origin attacks are blocked ---


class _FakeRequest:
    def __init__(self, headers):
        self.headers = headers


@pytest.fixture
def middleware():
    return TransportSecurityMiddleware(_transport_security_settings())


@pytest.mark.parametrize(
    "host,origin",
    [
        ("reasons.reasonsforge.com", None),  # same-origin browser client (no Origin header)
        ("reasons.reasonsforge.com", "https://reasons.reasonsforge.com"),
        ("localhost:8000", "http://localhost:5173"),  # local development
    ],
)
def test_valid_requests_pass(middleware, host, origin):
    headers = {"host": host}
    if origin:
        headers["origin"] = origin
    assert asyncio.run(middleware.validate_request(_FakeRequest(headers))) is None


def test_rebound_host_is_rejected(middleware):
    """A request whose Host header is not allowlisted is rejected (DNS rebinding)."""
    resp = asyncio.run(
        middleware.validate_request(
            _FakeRequest({"host": "evil.example.com", "origin": "https://reasons.reasonsforge.com"})
        )
    )
    assert resp is not None
    assert resp.status_code == 421


def test_cross_site_origin_is_rejected(middleware):
    """A browser request from a non-allowlisted origin is rejected."""
    resp = asyncio.run(
        middleware.validate_request(
            _FakeRequest({"host": "reasons.reasonsforge.com", "origin": "https://evil.example.com"})
        )
    )
    assert resp is not None
    assert resp.status_code == 403
