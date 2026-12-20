"""Tests for MCP domain resolution.

The UUID shortcut in `reasons_service.mcp._resolve` must only accept canonical
8-4-4-4-12 hex UUIDs. Malformed 36-character strings with four dashes (wrong
characters or wrong dash positions) must fall through to the REST resolve
endpoint instead of bypassing name resolution.
"""

from unittest.mock import patch

import pytest

from reasons_service.mcp import _is_uuid, _resolve

RESOLVED_ID = "123e4567-e89b-12d3-a456-426614174000"


class _FakeResponse:
    status_code = 200

    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


class _FakeAsyncClient:
    """Stands in for httpx.AsyncClient and records every instantiation."""

    instances: list["_FakeAsyncClient"] = []

    def __init__(self, *args, **kwargs):
        self.requests = []
        _FakeAsyncClient.instances.append(self)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc_info):
        return False

    async def get(self, url, params=None, headers=None, timeout=None):
        self.requests.append({"url": url, "params": params})
        return _FakeResponse({"id": RESOLVED_ID})


@pytest.fixture(autouse=True)
def _reset_fake_clients():
    _FakeAsyncClient.instances = []
    yield
    _FakeAsyncClient.instances = []


def _rest_calls():
    """(url, name param) for every REST request made through the fake client."""
    calls = []
    for client in _FakeAsyncClient.instances:
        for req in client.requests:
            calls.append((req["url"], (req["params"] or {}).get("name")))
    return calls


# ---------------------------------------------------------------------------
# _is_uuid: strict canonical UUID shape check
# ---------------------------------------------------------------------------


class TestIsUuid:
    def test_accepts_lowercase_uuid(self):
        assert _is_uuid("123e4567-e89b-12d3-a456-426614174000")

    def test_accepts_uppercase_uuid(self):
        assert _is_uuid("123E4567-E89B-12D3-A456-426614174000")

    def test_accepts_boundary_hex_values(self):
        assert _is_uuid("00000000-0000-0000-0000-000000000000")
        assert _is_uuid("ffffffff-ffff-ffff-ffff-ffffffffffff")

    def test_rejects_wrong_length(self):
        assert not _is_uuid("123e4567-e89b-12d3-a456-42661417400")
        assert not _is_uuid("123e4567-e89b-12d3-a456-4266141740000")

    def test_rejects_non_hex_characters(self):
        # 36 chars, four dashes — passes the old len/count heuristic.
        assert not _is_uuid("zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz")
        assert not _is_uuid("123e4567-e89b-12d3-a456-42661417zzzz")

    def test_rejects_misplaced_dashes(self):
        # 36 chars, four dashes, but not 8-4-4-4-12.
        assert not _is_uuid("1234-5678-9012-3456-0123456789abcdef")
        assert not _is_uuid("123456789012-3456-7890-1234-abcdef01")

    def test_rejects_wrong_dash_count(self):
        assert not _is_uuid("123e4567-e89b-12d3-a456-4266141740-0")
        assert not _is_uuid("123e4567e89b12d3a456426614174000")

    def test_rejects_domain_names(self):
        assert not _is_uuid("openshift")
        assert not _is_uuid("my.domain-name")


# ---------------------------------------------------------------------------
# _resolve: shortcut vs REST fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_resolve_shortcircuits_canonical_uuid():
    with patch("reasons_service.mcp.httpx.AsyncClient", _FakeAsyncClient):
        result = await _resolve("123e4567-e89b-12d3-a456-426614174000")
    assert result == "123e4567-e89b-12d3-a456-426614174000"
    assert _FakeAsyncClient.instances == []


@pytest.mark.asyncio
async def test_resolve_shortcircuits_uppercase_uuid():
    with patch("reasons_service.mcp.httpx.AsyncClient", _FakeAsyncClient):
        result = await _resolve("123E4567-E89B-12D3-A456-426614174000")
    assert result == "123E4567-E89B-12D3-A456-426614174000"
    assert _FakeAsyncClient.instances == []


@pytest.mark.asyncio
async def test_resolve_resolves_domain_name_via_rest():
    with patch("reasons_service.mcp.httpx.AsyncClient", _FakeAsyncClient):
        result = await _resolve("openshift")
    assert result == RESOLVED_ID
    calls = _rest_calls()
    assert len(calls) == 1
    assert calls[0][1] == "openshift"


@pytest.mark.asyncio
async def test_resolve_falls_back_to_rest_for_non_hex_shape():
    """36 chars + four dashes but invalid hex must hit the REST endpoint."""
    malformed = "zzzzzzzz-zzzz-zzzz-zzzz-zzzzzzzzzzzz"
    assert len(malformed) == 36 and malformed.count("-") == 4

    with patch("reasons_service.mcp.httpx.AsyncClient", _FakeAsyncClient):
        result = await _resolve(malformed)

    assert result == RESOLVED_ID
    calls = _rest_calls()
    assert len(calls) == 1
    assert calls[0][1] == malformed


@pytest.mark.asyncio
async def test_resolve_falls_back_to_rest_for_misplaced_dashes():
    """Four dashes in the wrong positions must hit the REST endpoint."""
    malformed = "1234-5678-9012-3456-0123456789abcdef"
    assert len(malformed) == 36 and malformed.count("-") == 4

    with patch("reasons_service.mcp.httpx.AsyncClient", _FakeAsyncClient):
        result = await _resolve(malformed)

    assert result == RESOLVED_ID
    calls = _rest_calls()
    assert len(calls) == 1
    assert calls[0][1] == malformed
