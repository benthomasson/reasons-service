"""Tests for MCP `list_beliefs` truth-value (status) filtering.

The default must request only IN beliefs; OUT beliefs are a deliberate
audit opt-in (`status="OUT"`), and any other status value is rejected so
retracted beliefs are never exposed as a general read path.
"""

import asyncio
import json
from unittest.mock import MagicMock, patch

import pytest
from mcp.shared.exceptions import McpError

from reasons_service.mcp import list_beliefs

DOMAIN_ID = "00000000-0000-0000-0000-000000000001"


class _FakeAsyncClient:
    """Minimal httpx.AsyncClient double that records the GET call."""

    def __init__(self, payload=None):
        self.payload = payload if payload is not None else {"nodes": [], "count": 0}
        self.get_calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, params=None, headers=None, timeout=None):
        self.get_calls.append(MagicMock(kwargs={"url": url, "params": params}))
        return MagicMock(json=lambda: self.payload)


@pytest.fixture
def fake_client():
    """Patch httpx.AsyncClient so no real network I/O happens."""
    instances = []

    def factory(*args, **kwargs):
        client = _FakeAsyncClient()
        instances.append(client)
        return client

    with patch("reasons_service.mcp.httpx.AsyncClient", factory), patch(
        "reasons_service.mcp._headers", return_value={}
    ):
        yield instances


def _get_call(instances):
    assert instances, "no HTTP client was created"
    return instances[-1].get_calls[-1].kwargs


def test_default_status_requests_in_beliefs(fake_client):
    """Omitting status asks the REST layer for IN beliefs only."""
    asyncio.run(list_beliefs(domain=DOMAIN_ID))

    assert _get_call(fake_client)["params"]["status"] == "IN"


def test_default_status_hides_retracted_beliefs(fake_client):
    """The default payload is whatever REST returns, but only for the IN filter."""
    fake_client.clear()
    result = asyncio.run(list_beliefs(domain=DOMAIN_ID))
    assert json.loads(result)["nodes"] == []
    assert _get_call(fake_client)["params"]["status"] == "IN"


def test_explicit_out_status_is_forwarded(fake_client):
    """status="OUT" is the explicit audit opt-in and is passed through."""
    asyncio.run(list_beliefs(status="OUT", domain=DOMAIN_ID))

    assert _get_call(fake_client)["params"]["status"] == "OUT"


def test_explicit_in_status_is_forwarded(fake_client):
    asyncio.run(list_beliefs(status="IN", domain=DOMAIN_ID))

    assert _get_call(fake_client)["params"]["status"] == "IN"


def test_invalid_status_is_rejected_before_any_request(fake_client):
    """Anything but IN/OUT must fail fast, before any network I/O happens."""
    for bad in ("", "ALL", "all", "in", "out", "1; DROP TABLE nodes", None):
        with pytest.raises(McpError, match="status"):
            asyncio.run(list_beliefs(status=bad, domain=DOMAIN_ID))

    assert fake_client == [], "network client created for invalid status"


def test_status_is_always_sent_to_rest(fake_client):
    """No status-less (unfiltered) REST call is reachable from this tool."""
    asyncio.run(list_beliefs(status="IN", domain=DOMAIN_ID))

    params = _get_call(fake_client)["params"]
    assert params["status"] == "IN"
