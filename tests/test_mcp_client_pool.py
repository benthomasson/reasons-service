"""Test that MCP tools reuse a shared pooled httpx client instead of creating one per call."""

from unittest.mock import patch

import httpx
import pytest

import reasons_service.mcp as mcp_module
from reasons_service.mcp import _client

DOMAIN_UUID = "00000000-0000-0000-0000-000000000001"


@pytest.fixture(autouse=True)
def reset_shared_client():
    """Give each test a clean shared client, and clear it afterwards.

    Tests that build a real httpx.AsyncClient close it themselves; the fake
    clients used in the patched tests need no teardown.
    """
    mcp_module._shared_client = None
    yield
    mcp_module._shared_client = None


class _FakeResponse:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class _FakeClient:
    """Records calls; handed out by a patched httpx.AsyncClient constructor."""

    instances = []

    def __init__(self, **kwargs):
        self.kwargs = kwargs
        self.calls = 0
        self.is_closed = False
        self.urls = []
        _FakeClient.instances.append(self)

    async def get(self, url, *args, **kwargs):
        self.calls += 1
        self.urls.append(url)
        if "/resolve" in url:
            return _FakeResponse({"id": DOMAIN_UUID})
        return _FakeResponse({"ok": True})

    async def aclose(self):
        self.is_closed = True


@pytest.mark.asyncio
async def test_client_is_shared_between_calls():
    """Repeated calls to _client() must return the same AsyncClient instance."""
    first = _client()
    second = _client()
    assert first is second
    assert first is mcp_module._shared_client
    assert not first.is_closed
    assert first.timeout == httpx.Timeout(mcp_module.TIMEOUT)
    # Pooled transport limits are configured for connection reuse
    assert first.timeout.read == mcp_module.TIMEOUT
    await first.aclose()


@pytest.mark.asyncio
async def test_client_is_recreated_after_close():
    """A closed client (e.g. after app shutdown) is transparently rebuilt."""
    first = _client()
    await first.aclose()
    second = _client()
    assert second is not first
    assert not second.is_closed
    await second.aclose()


@pytest.mark.asyncio
async def test_tool_calls_do_not_create_a_client_per_call():
    """Multiple tool invocations must all flow through one pooled client."""
    _FakeClient.instances = []

    with patch.object(httpx, "AsyncClient", _FakeClient):
        await mcp_module.list_domains(limit=5)
        await mcp_module.list_domains(limit=5)
        # UUID form: no resolve round-trip; name form: resolve + tool call
        await mcp_module.get_belief("b1", DOMAIN_UUID)
        await mcp_module.get_belief("b1", "named-domain")

    assert len(_FakeClient.instances) == 1, "each tool call must not create a new client"
    client = _FakeClient.instances[0]
    # list_domains x2, get_belief(uuid), resolve + get_belief(name)
    assert client.calls == 5
    assert any("/resolve" in url for url in client.urls)
    assert mcp_module._shared_client is client


@pytest.mark.asyncio
async def test_pooled_client_uses_keepalive_limits():
    """The shared client is configured with an explicit connection pool."""
    _FakeClient.instances = []

    with patch.object(httpx, "AsyncClient", _FakeClient):
        _client()

    assert len(_FakeClient.instances) == 1
    kwargs = _FakeClient.instances[0].kwargs
    assert kwargs["timeout"] == mcp_module.TIMEOUT
    assert kwargs["limits"].max_keepalive_connections > 0
    assert kwargs["limits"].max_connections >= kwargs["limits"].max_keepalive_connections
    assert kwargs["follow_redirects"] is True
