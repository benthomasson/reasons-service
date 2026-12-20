"""Tests for the agent-oriented MCP read tools (issue #182).

Covers the composite read primitives added to reasons_service.mcp:
get_beliefs (batch), get_belief_tags, get_neighborhood, get_domain_stats,
list_source_entries, and the read purity of list_topics.
"""

import asyncio
import json
from typing import Callable

import httpx
import pytest

import reasons_service.mcp as mcp_module

DOMAIN_ID = "00000000-0000-0000-0000-000000000001"


def _run(coro):
    return asyncio.run(coro)


def _route(harness):
    """Build a MockTransport handler that records requests and delegates to *harness*.

    The harness receives (method, path, params) and returns an
    (httpx.Response | None). Returning None yields a 404.
    """
    seen: list[httpx.Request] = []

    async def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        params = dict(request.url.params)
        response = harness(request.method, request.url.path, params)
        if response is None:
            return httpx.Response(404, json={"detail": "Not found"})
        return response

    return handler, seen


def _install(monkeypatch, handler: Callable):
    """Patch httpx.AsyncClient inside reasons_service.mcp to use a MockTransport."""

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return httpx.AsyncClient(*args, **kwargs)

    monkeypatch.setattr(mcp_module.httpx, "AsyncClient", factory)


def _json_response(body, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=body)


@pytest.fixture
def resolved(monkeypatch):
    """Bypass domain-name resolution and auth headers."""
    monkeypatch.setattr(mcp_module, "_resolve", _resolve_stub)


async def _resolve_stub(domain: str) -> str:
    return DOMAIN_ID


# --- get_beliefs (batch fetch) ---


def test_get_beliefs_batches_requests_and_preserves_order(resolved, monkeypatch):
    def harness(method, path, params):
        if path.endswith("/beliefs/a"):
            return _json_response({"id": "a", "text": "first"})
        if path.endswith("/beliefs/b"):
            return _json_response({"id": "b", "text": "second"})
        return None

    handler, seen = _route(harness)
    _install(monkeypatch, handler)

    result = json.loads(_run(mcp_module.get_beliefs(["a", "b", "a"], DOMAIN_ID)))

    assert result["requested"] == 2  # duplicates deduplicated
    assert [item["id"] for item in result["items"]] == ["a", "b"]
    assert result["items"][0]["text"] == "first"
    # All lookups were GETs over the same tool call
    assert all(r.method == "GET" for r in seen)


def test_get_beliefs_caps_fanout(resolved, monkeypatch):
    handler, seen = _route(lambda method, path, params: None)
    _install(monkeypatch, handler)

    many = [f"node-{i}" for i in range(100)]
    _run(mcp_module.get_beliefs(many, DOMAIN_ID))

    assert len(seen) == mcp_module.MAX_FANOUT


def test_get_beliefs_isolates_missing_beliefs(resolved, monkeypatch):
    def harness(method, path, params):
        if path.endswith("/beliefs/known"):
            return _json_response({"id": "known"})
        return None

    handler, _ = _route(harness)
    _install(monkeypatch, handler)

    result = json.loads(
        _run(mcp_module.get_beliefs(["known", "missing"], DOMAIN_ID))
    )

    assert result["items"][0]["id"] == "known"
    assert result["items"][1] == {"error": "Not found"}


# --- get_belief_tags ---


def test_get_belief_tags_proxies_tags_endpoint(resolved, monkeypatch):
    def harness(method, path, params):
        if path.endswith("/beliefs/some-node/tags"):
            return _json_response(
                {
                    "node_id": "some-node",
                    "direct_tags": ["alpha"],
                    "inherited_tags": ["beta"],
                }
            )
        return None

    handler, seen = _route(harness)
    _install(monkeypatch, handler)

    result = json.loads(_run(mcp_module.get_belief_tags("some-node", DOMAIN_ID)))

    assert result["direct_tags"] == ["alpha"]
    assert result["inherited_tags"] == ["beta"]
    assert any(r.url.path.endswith("/tags") for r in seen)


# --- get_neighborhood (one-call context assembly) ---


def test_get_neighborhood_assembles_context_in_one_call(resolved, monkeypatch):
    def harness(method, path, params):
        if path.endswith("/beliefs/n1/explain"):
            return _json_response({"status": "IN", "justifications": []})
        if path.endswith("/beliefs/n1/what-if"):
            return _json_response({"retracted": ["n1"], "cascade": []})
        if path.endswith("/beliefs/n1"):
            return _json_response({"id": "n1", "truth_value": "IN"})
        return None

    handler, seen = _route(harness)
    _install(monkeypatch, handler)

    result = json.loads(_run(mcp_module.get_neighborhood("n1", DOMAIN_ID)))

    assert result["belief"]["id"] == "n1"
    assert result["explanation"]["status"] == "IN"
    assert result["what_if_retract"]["retracted"] == ["n1"]
    # Exactly three internal reads served the composite call
    assert len(seen) == 3


# --- get_domain_stats (one-call orientation) ---


def test_get_domain_stats_combines_orientation_data(resolved, monkeypatch):
    def harness(method, path, params):
        if path.endswith(f"/api/domains/{DOMAIN_ID}"):
            return _json_response(
                {
                    "id": DOMAIN_ID,
                    "name": "demo",
                    "description": "demo domain",
                    "source_count": 3,
                    "entry_count": 4,
                    "belief_count": 10,
                }
            )
        if path.endswith("/beliefs") and params.get("status") == "IN":
            return _json_response({"items": [], "total": 8})
        if path.endswith("/beliefs") and params.get("status") == "OUT":
            return _json_response({"items": [], "total": 2})
        if path.endswith("/topics"):
            return _json_response({"items": [{"name": "mcp", "belief_count": 7}]})
        if path.endswith("/issues"):
            return _json_response({"gated": [{"id": "g1"}, {"id": "g2"}]})
        return None

    handler, seen = _route(harness)
    _install(monkeypatch, handler)

    result = json.loads(_run(mcp_module.get_domain_stats(DOMAIN_ID)))

    assert result["domain"]["name"] == "demo"
    assert result["counts"] == {
        "sources": 3,
        "entries": 4,
        "beliefs_total": 10,
        "beliefs_in": 8,
        "beliefs_out": 2,
    }
    assert result["topics"] == [{"name": "mcp", "belief_count": 7}]
    assert result["gated_count"] == 2
    # One composite call, five internal reads, all concurrent-safe GETs
    assert len(seen) == 5


# --- list_source_entries ---


def test_list_source_entries_paginates(resolved, monkeypatch):
    def harness(method, path, params):
        if path.endswith("/sources/doc-slug/entries"):
            return _json_response(
                {"items": [{"id": "e1"}], "total": 1, "limit": 10, "offset": 5}
            )
        return None

    handler, seen = _route(harness)
    _install(monkeypatch, handler)

    result = json.loads(
        _run(
            mcp_module.list_source_entries("doc-slug", DOMAIN_ID, limit=10, offset=5)
        )
    )

    assert result["items"] == [{"id": "e1"}]
    assert seen[0].url.params["limit"] == "10"
    assert seen[0].url.params["offset"] == "5"


# --- list_topics read purity ---


def test_list_topics_is_pure_read_by_default(resolved, monkeypatch):
    def harness(method, path, params):
        assert method == "GET", "list_topics must not write by default"
        if path.endswith("/topics"):
            return _json_response({"items": [], "total": 0})
        return None

    handler, seen = _route(harness)
    _install(monkeypatch, handler)

    result = json.loads(_run(mcp_module.list_topics(DOMAIN_ID)))

    assert result["items"] == []
    assert not any(r.url.path.endswith("/topics/generate") for r in seen)


def test_list_topics_generation_is_opt_in(resolved, monkeypatch):
    generated = {"done": False}

    def harness(method, path, params):
        if method == "POST" and path.endswith("/topics/generate"):
            generated["done"] = True
            return _json_response({"generated": 3})
        if method == "GET" and path.endswith("/topics"):
            return _json_response(
                {"items": [{"name": "new-topic", "belief_count": 3}], "total": 1}
            )
        return None

    handler, _ = _route(harness)
    _install(monkeypatch, handler)

    result = json.loads(_run(mcp_module.list_topics(DOMAIN_ID, generate=True)))

    assert generated["done"] is True
    assert result["items"] == [{"name": "new-topic", "belief_count": 3}]


# --- helpers ---


def test_gather_json_collects_exceptions_as_errors():
    async def boom():
        raise RuntimeError("kaboom")

    async def ok():
        return {"fine": True}

    class FakeClient:
        pass

    results = _run(mcp_module._gather_json(FakeClient(), [boom(), ok()]))
    assert results[0] == {"error": "kaboom"}
    assert results[1] == {"fine": True}


def test_get_json_returns_error_object_on_404():
    async def not_found(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"detail": "Not found"})

    async def main():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(not_found), base_url="http://testserver"
        ) as client:
            return await mcp_module._get_json(client, f"{DOMAIN_ID}/beliefs/nope")

    assert _run(main()) == {"error": "Not found"}


def test_get_json_raises_on_server_error():
    async def server_error(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, json={"detail": "boom"})

    async def main():
        async with httpx.AsyncClient(
            transport=httpx.MockTransport(server_error), base_url="http://testserver"
        ) as client:
            return await mcp_module._get_json(client, f"{DOMAIN_ID}/beliefs/nope")

    with pytest.raises(httpx.HTTPStatusError):
        _run(main())
