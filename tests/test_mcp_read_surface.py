"""Tests for the MCP read-surface remediation (issue #188).

Covers the operational hazards the read surface used to amplify:

1. Per-call HTTP client construction (connection/DNS cost per tool call).
2. Composite proxy reads — `explain_belief` used to issue two REST calls.
3. Hidden writes in read tools — `list_topics` auto-generated topics.
4. Missing agent query primitives — batch get_beliefs, get_domain_stats,
   get_neighborhood now exist and are single round trips.

All tests are synchronous (async entry points are driven with asyncio.run)
to match the existing suite, which has no asyncio pytest plugin configured.
"""

import asyncio
import inspect
import json
from unittest.mock import patch

import httpx
import pytest

from reasons_service import mcp as mcp_mod

DOMAIN = "00000000-0000-0000-0000-000000000001"


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("error", request=None, response=None)

    def json(self):
        return self._payload


class RecordingClient:
    """Stands in for the pooled client; records every request."""

    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    async def get(self, url, params=None, headers=None):
        self.calls.append(("GET", url, params))
        return self.responses.pop(0)

    async def post(self, url, params=None, json=None, headers=None):
        self.calls.append(("POST", url, json))
        return self.responses.pop(0)

    async def put(self, url, params=None, json=None, headers=None):
        self.calls.append(("PUT", url, json))
        return self.responses.pop(0)

    async def delete(self, url, params=None, headers=None):
        self.calls.append(("DELETE", url, params))
        return self.responses.pop(0)


def _proxy_patches(recording):
    return (
        patch.object(mcp_mod, "_shared_client", return_value=recording),
        patch.object(mcp_mod, "_resolve", return_value=DOMAIN),
        patch.object(mcp_mod, "_headers", return_value={}),
    )


@pytest.fixture(autouse=True)
def reset_pooled_client():
    """Isolate the module-level pooled client between tests."""
    mcp_mod._client = None
    yield


# --- Pooled client ---


def test_shared_client_is_singleton():
    first = mcp_mod._shared_client()
    second = mcp_mod._shared_client()
    assert first is second
    assert isinstance(first, httpx.AsyncClient)


def test_shared_client_recreates_after_close():
    async def run():
        old = mcp_mod._shared_client()
        await mcp_mod._close_shared_client()
        new = mcp_mod._shared_client()
        await mcp_mod._close_shared_client()
        return old, new

    old, new = asyncio.run(run())
    assert old is not new
    assert old.is_closed
    assert not new.is_closed


def test_shared_client_pools_connections():
    client = mcp_mod._shared_client()
    assert client.timeout == httpx.Timeout(mcp_mod.TIMEOUT)
    pool = client._transport._pool
    assert pool._max_connections == 20
    assert pool._max_keepalive_connections == 20


# --- Tools must not construct their own clients ---


@pytest.mark.parametrize(
    "tool_name",
    [
        "deep_search",
        "search",
        "explain_belief",
        "what_if",
        "get_belief",
        "get_beliefs",
        "get_neighborhood",
        "get_domain_stats",
        "find_issues",
        "list_beliefs",
        "list_domains",
        "list_topics",
        "list_entries",
        "get_entry",
        "list_sources",
        "get_source",
        "list_summaries",
        "get_summary",
        "propose_belief",
        "propose_retraction",
        "list_proposals",
        "get_proposal",
        "accept_proposal",
        "reject_proposal",
        "withdraw_proposal",
    ],
)
def test_tools_do_not_construct_clients(tool_name):
    """No tool may create its own httpx.AsyncClient — they must share one."""
    body = inspect.getsource(getattr(mcp_mod, tool_name))
    assert "httpx.AsyncClient(" not in body, f"{tool_name} constructs its own client"


def test_resolve_uses_shared_client():
    body = inspect.getsource(mcp_mod._resolve)
    assert "httpx.AsyncClient(" not in body


# --- Composite read decomposition ---


def test_explain_belief_is_single_request():
    async def run():
        recording = RecordingClient([
            FakeResponse({"belief": {"id": "b1", "text": "t"}, "explanation": {"steps": []}}),
        ])
        patches = _proxy_patches(recording)
        with patches[0], patches[1], patches[2]:
            return await mcp_mod.explain_belief(node_id="b1", domain=DOMAIN), recording

    out, recording = asyncio.run(run())
    payload = json.loads(out)
    assert payload["belief"]["id"] == "b1"
    assert len(recording.calls) == 1, "explain_belief must be a single round trip"
    method, url, _ = recording.calls[0]
    assert method == "GET"
    assert url.endswith(f"/api/domains/{DOMAIN}/beliefs/b1/full")


# --- New agent query primitives ---


def test_get_beliefs_batches_ids_into_one_request():
    async def run():
        recording = RecordingClient([FakeResponse({"items": [], "requested": 3, "found": 0})])
        patches = _proxy_patches(recording)
        with patches[0], patches[1], patches[2]:
            await mcp_mod.get_beliefs(node_ids=["a", "b", "c"], domain=DOMAIN)
        return recording

    recording = asyncio.run(run())
    assert len(recording.calls) == 1
    method, url, params = recording.calls[0]
    assert url.endswith(f"/api/domains/{DOMAIN}/beliefs/batch")
    assert params == {"node_ids": "a,b,c"}


def test_get_neighborhood_single_request_with_depth():
    async def run():
        recording = RecordingClient([
            FakeResponse({"belief": {}, "antecedents": [], "dependents": [], "depth": 2}),
        ])
        patches = _proxy_patches(recording)
        with patches[0], patches[1], patches[2]:
            await mcp_mod.get_neighborhood(node_id="b1", domain=DOMAIN, depth=2)
        return recording

    recording = asyncio.run(run())
    assert len(recording.calls) == 1
    method, url, params = recording.calls[0]
    assert url.endswith(f"/api/domains/{DOMAIN}/beliefs/b1/neighborhood")
    assert params == {"depth": 2}


def test_get_domain_stats_single_request():
    async def run():
        recording = RecordingClient([FakeResponse({"beliefs_in": 1, "beliefs_out": 0})])
        patches = _proxy_patches(recording)
        with patches[0], patches[1], patches[2]:
            await mcp_mod.get_domain_stats(domain=DOMAIN)
        return recording

    recording = asyncio.run(run())
    assert len(recording.calls) == 1
    method, url, params = recording.calls[0]
    assert url.endswith(f"/api/domains/{DOMAIN}/stats")


# --- Read tools must be pure reads ---


def test_list_topics_is_a_pure_read():
    async def run():
        recording = RecordingClient([
            FakeResponse({"items": [], "total": 0, "limit": 50, "offset": 0}),
        ])
        patches = _proxy_patches(recording)
        with patches[0], patches[1], patches[2]:
            await mcp_mod.list_topics(domain=DOMAIN)
        return recording

    recording = asyncio.run(run())
    assert len(recording.calls) == 1, "list_topics must not fall back to generating topics"
    method, url, _ = recording.calls[0]
    assert method == "GET"
    assert url.endswith(f"/api/domains/{DOMAIN}/topics")
    assert not any(c[1].endswith("/topics/generate") for c in recording.calls)


def test_list_topics_source_contains_no_write():
    body = inspect.getsource(mcp_mod.list_topics)
    assert "topics/generate" not in body
    assert ".post(" not in body
