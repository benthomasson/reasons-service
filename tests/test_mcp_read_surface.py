"""Tests for the MCP read surface: pooled proxy calls, composite read
decomposition, and the agent-oriented batch/stats/neighborhood primitives.

Regression coverage for the stateless-JSON timeout failure mode where missing
read primitives and composite non-pooled proxy calls could push a single tool
call past the intermediary read timeout.
"""

import asyncio
import json
from unittest.mock import patch

try:  # pragma: no cover - pytest import guard for manual harnesses
    import pytest
except ImportError:  # pragma: no cover
    pytest = None

from reasons_service import mcp as mcp_module

DOMAIN_ID = "00000000-0000-0000-0000-000000000001"


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")


class FakeAsyncClient:
    """Stand-in for httpx.AsyncClient that records requests and hands back
    canned responses. All request methods are coroutines, like the real thing.
    """

    def __init__(self, responses, delay_suspensions=20, clock=None):
        # responses: callable(method, path) -> FakeResponse
        self.responses = responses
        self.delay_suspensions = delay_suspensions
        self.requests = []
        self.clock = clock if clock is not None else self
        self.closed = False

    def is_closed(self):
        return self.closed

    async def aclose(self):
        self.closed = True

    async def request(self, method, url, **kwargs):
        path = url[len(mcp_module.BASE_URL):] if url.startswith(mcp_module.BASE_URL) else url
        self.requests.append((method, path, kwargs))
        # Let sibling requests start before the response resolves. If a tool
        # awaits this before issuing its other reads, a test that counts
        # in-flight requests will catch it below.
        for _ in range(self.delay_suspensions):
            await asyncio.sleep(0)
        return self.responses(method, path)

    async def get(self, url, **kwargs):
        return await self.request("GET", url, **kwargs)

    async def post(self, url, **kwargs):
        return await self.request("POST", url, **kwargs)

    async def put(self, url, **kwargs):
        return await self.request("PUT", url, **kwargs)

    async def delete(self, url, **kwargs):
        return await self.request("DELETE", url, **kwargs)


class ClientFactory:
    """Patches httpx.AsyncClient and hands out one shared instance, recording
    how many instances were constructed."""

    def __init__(self, responses):
        self.responses = responses
        self.created = 0
        self.client = None

    def __call__(self, *args, **kwargs):
        self.created += 1
        self.client = FakeAsyncClient(self.responses)
        return self.client

    def patch(self):
        return patch("reasons_service.mcp.httpx.AsyncClient", self)


def run(coro):
    return asyncio.run(coro)


def ok(payload=None, **extra):
    base = {} if payload is None else payload
    base.update(extra)
    return FakeResponse(payload=base)


# --- Connection pooling ---


def test_no_tool_creates_its_own_async_client():
    """Every tool must reuse the shared pooled client instead of constructing
    a fresh httpx.AsyncClient per call (each of which pays DNS + TCP/TLS
    setup and multiplies load on the single-worker service)."""

    def responses(method, path):
        return FakeResponse(payload={"items": []})

    factory = ClientFactory(responses)

    async def call_all():
        await mcp_module.list_domains()
        await mcp_module.list_beliefs(domain=DOMAIN_ID)
        await mcp_module.get_belief("n", DOMAIN_ID)
        await mcp_module.find_issues(DOMAIN_ID)
        await mcp_module.explain_belief("n", DOMAIN_ID)
        await mcp_module.get_beliefs(["a", "b"], DOMAIN_ID)
        await mcp_module.get_domain_stats(DOMAIN_ID)
        await mcp_module.get_neighborhood("n", DOMAIN_ID)
        await mcp_module.list_topics(DOMAIN_ID)

    with factory.patch():
        run(call_all())

    assert factory.created == 1, (
        f"expected exactly one shared pooled client across tool calls, "
        f"constructed {factory.created}"
    )


def test_headers_are_forwarded_on_pooled_requests():
    captured = {}

    def responses(method, path):
        return FakeResponse(payload={})

    factory = ClientFactory(responses)

    async def call():
        with patch.object(mcp_module, "_headers", return_value={"Authorization": "Bearer t"}):
            await mcp_module.list_domains()

    with factory.patch():
        run(call())

    _, _, kwargs = factory.client.requests[-1]
    assert kwargs["headers"] == {"Authorization": "Bearer t"}


# --- Composite read decomposition ---


def test_explain_belief_issues_reads_concurrently():
    """explain_belief must issue both internal reads concurrently, so the tool
    costs one round-trip of latency instead of two sequential ones."""

    def responses(method, path):
        # Every response resolves only after suspending the loop a few times.
        # If explain_belief awaited the first read before issuing the second,
        # the sibling request would never appear while this one is resolving.
        assert len(factory.client.requests) == 2, (
            "explain_belief awaited the first read before issuing the second: "
            f"{[r[1] for r in factory.client.requests]}"
        )
        if path.endswith("/explain"):
            return FakeResponse(payload={"steps": [{"node": "n"}]})
        return FakeResponse(payload={"id": "n", "truth_value": "IN"})

    factory = ClientFactory(responses)

    async def call():
        return await mcp_module.explain_belief("n", DOMAIN_ID)

    with factory.patch():
        result = json.loads(run(call()))

    assert result["belief"]["id"] == "n"
    assert result["explanation"] == {"steps": [{"node": "n"}]}
    requested = sorted({r[1] for r in factory.client.requests})
    assert requested == [
        f"/api/domains/{DOMAIN_ID}/beliefs/n",
        f"/api/domains/{DOMAIN_ID}/beliefs/n/explain",
    ]


def test_list_topics_does_not_generate_topics():
    """list_topics is a pure read: an empty topics list must not trigger the
    write-side POST /topics/generate call (which also tripled latency)."""
    calls = []

    def responses(method, path):
        calls.append((method, path))
        return FakeResponse(payload={"items": [], "total": 0})

    factory = ClientFactory(responses)

    async def call():
        return await mcp_module.list_topics(DOMAIN_ID)

    with factory.patch():
        result = json.loads(run(call()))

    assert result == {"items": [], "total": 0}
    assert calls == [("GET", f"/api/domains/{DOMAIN_ID}/topics")], calls


# --- New agent-oriented read primitives ---


def test_get_domain_stats_single_call():
    """get_domain_stats must fetch network counts in one internal REST call."""
    calls = []

    def responses(method, path):
        calls.append((method, path))
        return FakeResponse(
            payload={
                "nodes": [{"id": "a", "text": "t", "truth_value": "IN",
                           "justification_count": 0}],
                "in_count": 4,
                "out_count": 1,
                "total": 5,
                "premise_count": 2,
                "derived_count": 3,
                "challenged_count": 0,
                "superseded_count": 0,
                "by_namespace": {"(default)": {"in": 4, "out": 1, "total": 5}},
            }
        )

    factory = ClientFactory(responses)

    async def call():
        return await mcp_module.get_domain_stats(DOMAIN_ID)

    with factory.patch():
        result = json.loads(run(call()))

    assert calls == [("GET", f"/api/domains/{DOMAIN_ID}/beliefs/status")], calls
    assert result["in_count"] == 4
    assert result["out_count"] == 1
    assert result["total"] == 5
    assert result["premise_count"] == 2
    assert result["derived_count"] == 3
    assert result["by_namespace"]["(default)"]["total"] == 5
    # The unbounded per-node listing is not part of the stats payload.
    assert "nodes" not in result


def test_get_neighborhood_single_call():
    """get_neighborhood must return belief + justifications + dependents from
    one internal REST call."""
    calls = []
    payload = {
        "id": "n",
        "text": "belief text",
        "truth_value": "IN",
        "justifications": [
            {"type": "SL", "antecedents": ["a"], "outlist": [], "label": ""}
        ],
        "dependents": ["d1", "d2"],
    }

    def responses(method, path):
        calls.append((method, path))
        return FakeResponse(payload=payload)

    factory = ClientFactory(responses)

    async def call():
        return await mcp_module.get_neighborhood("n", DOMAIN_ID)

    with factory.patch():
        result = json.loads(run(call()))

    assert calls == [("GET", f"/api/domains/{DOMAIN_ID}/beliefs/n")], calls
    assert result["justifications"][0]["antecedents"] == ["a"]
    assert result["dependents"] == ["d1", "d2"]


def test_get_beliefs_batches_concurrently():
    """get_beliefs must issue every per-belief read concurrently, so a batch
    costs one round-trip of latency rather than N sequential ones."""

    def responses(method, path):
        assert len(factory.client.requests) == 3, (
            "batched requests not issued concurrently: "
            f"{[r[1] for r in factory.client.requests]}"
        )
        return FakeResponse(payload={"id": path.rsplit("/", 1)[-1]})

    factory = ClientFactory(responses)

    async def call():
        return await mcp_module.get_beliefs(["a", "b", "c"], DOMAIN_ID)

    with factory.patch():
        result = json.loads(run(call()))

    assert [b["id"] for b in result["beliefs"]] == ["a", "b", "c"]
    assert result["errors"] == []


def test_get_beliefs_is_bounded():
    """A batch larger than MAX_BATCH must be rejected without issuing any
    internal REST calls (unbounded reads amplify load)."""
    calls = []

    def responses(method, path):
        calls.append((method, path))
        return FakeResponse(payload={})

    factory = ClientFactory(responses)

    async def call():
        return await mcp_module.get_beliefs(
            [f"n{i}" for i in range(mcp_module.MAX_BATCH + 1)], DOMAIN_ID
        )

    with factory.patch():
        result = json.loads(run(call()))

    assert "error" in result
    assert result["max"] == mcp_module.MAX_BATCH
    assert result["requested"] == mcp_module.MAX_BATCH + 1
    assert calls == []


def test_get_beliefs_deduplicates_and_reports_missing():
    """Duplicate IDs are fetched once; missing beliefs are reported per
    belief instead of failing the whole batch."""
    calls = []

    def responses(method, path):
        calls.append((method, path))
        if path.endswith("/beliefs/gone"):
            return FakeResponse(payload={"error": "Belief not found", "id": "gone"})
        return FakeResponse(payload={"id": path.rsplit("/", 1)[-1]})

    factory = ClientFactory(responses)

    async def call():
        return await mcp_module.get_beliefs(["a", "a", "gone"], DOMAIN_ID)

    with factory.patch():
        result = json.loads(run(call()))

    assert [b["id"] for b in result["beliefs"]] == ["a"]
    assert result["errors"] == [{"id": "gone", "error": "Belief not found"}]
    assert [c[1] for c in calls].count(f"/api/domains/{DOMAIN_ID}/beliefs/a") == 1


def test_get_beliefs_empty_batch_issues_no_calls():
    calls = []

    def responses(method, path):
        calls.append((method, path))
        return FakeResponse(payload={})

    factory = ClientFactory(responses)

    async def call():
        return await mcp_module.get_beliefs([], DOMAIN_ID)

    with factory.patch():
        result = json.loads(run(call()))

    assert result == {"beliefs": [], "errors": []}
    assert calls == []


def test_get_beliefs_batches_are_registered_as_one_tool():
    """The batch tool must be part of the advertised MCP tool list."""
    tools = run(mcp_module.mcp.list_tools())
    names = {t.name for t in tools}
    assert {"get_beliefs", "get_domain_stats", "get_neighborhood"} <= names
