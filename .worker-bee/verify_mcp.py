"""Verification for issue #188 changes (pytest is unavailable in this sandbox)."""

import asyncio
import json
import os
import sys
import uuid
from unittest.mock import MagicMock, patch

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///data/reasons.db")
sys.path.insert(0, "/tmp/fix-issue-da_ec5_y/repo")

DOMAIN = "00000000-0000-0000-0000-000000000001"

# --- 1. Module imports + new symbols exist ---
import reasons_service.mcp as mcp_mod
import reasons_service.api.data as data_mod

assert hasattr(mcp_mod, "_shared_client"), "missing _shared_client"
assert hasattr(mcp_mod, "_close_shared_client"), "missing _close_shared_client"
assert hasattr(data_mod, "MAX_BATCH_NODES") and data_mod.MAX_BATCH_NODES == 25
assert hasattr(data_mod, "MAX_NEIGHBORHOOD_DEPTH") and data_mod.MAX_NEIGHBORHOOD_DEPTH == 3

# --- 2. Pooled client: same instance across calls, no per-call construction ---
import httpx

c1 = mcp_mod._shared_client()
c2 = mcp_mod._shared_client()
assert c1 is c2, "client not pooled"
assert isinstance(c1, httpx.AsyncClient)
assert c1.timeout == httpx.Timeout(120.0), c1.timeout

# recreate-after-close semantics
async def _recreate():
    await mcp_mod._close_shared_client()
    c3 = mcp_mod._shared_client()
    return c3

c3 = asyncio.run(_recreate())
assert c3 is not c1 and isinstance(c3, httpx.AsyncClient)
asyncio.run(mcp_mod._close_shared_client())
print("OK: pooled client singleton + close/recreate")

# --- 3. No tool creates a fresh httpx.AsyncClient per call anymore ---
import inspect

src = inspect.getsource(mcp_mod)
tool_fns = [name for name, obj in vars(mcp_mod).items()
            if inspect.iscoroutinefunction(obj) and name not in
            ("google_oauth_callback", "_close_shared_client", "_shared_client")]
bad = []
for name in tool_fns:
    body = inspect.getsource(getattr(mcp_mod, name))
    if "httpx.AsyncClient(" in body:
        bad.append(name)
assert not bad, f"tools still constructing clients: {bad}"
print(f"OK: none of {len(tool_fns)} tool functions construct an AsyncClient")

# _resolve must also use the shared client
resolve_src = inspect.getsource(mcp_mod._resolve)
assert "httpx.AsyncClient(" not in resolve_src
print("OK: _resolve uses pooled client")

# --- 4. explain_belief issues exactly ONE request ---
calls = []


class FakeResponse:
    def __init__(self, payload, status_code=200):
        self._payload = payload
        self.status_code = status_code

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("err", request=MagicMock(), response=MagicMock())

    def json(self):
        return self._payload


class RecordingClient:
    """Stands in for the pooled client; records request method/url/params."""

    def __init__(self, responses):
        self.responses = list(responses)

    async def get(self, url, params=None, headers=None):
        calls.append(("GET", url, params))
        return self.responses.pop(0)

    async def post(self, url, params=None, json=None, headers=None):
        calls.append(("POST", url, json))
        return self.responses.pop(0)

    async def put(self, url, params=None, json=None, headers=None):
        calls.append(("PUT", url, json))
        return self.responses.pop(0)

    async def delete(self, url, params=None, headers=None):
        calls.append(("DELETE", url, params))
        return self.responses.pop(0)


async def _run_explain():
    recording = RecordingClient([
        FakeResponse({"belief": {"id": "b1", "text": "t"}, "explanation": {"steps": []}}),
    ])
    with patch.object(mcp_mod, "_shared_client", return_value=recording):
        with patch.object(mcp_mod, "_resolve", return_value=DOMAIN):
            with patch.object(mcp_mod, "_headers", return_value={}):
                out = await mcp_mod.explain_belief(node_id="b1", domain=DOMAIN)
    return out


out = asyncio.run(_run_explain())
payload = json.loads(out)
assert payload["belief"]["id"] == "b1"
assert len(calls) == 1, f"explain_belief made {len(calls)} calls: {calls}"
method, url, params = calls[0]
assert url.endswith(f"/api/domains/{DOMAIN}/beliefs/b1/full"), url
print("OK: explain_belief = 1 request to /full (was 2)")

# --- 5. get_beliefs batch = single request, joins IDs ---
calls.clear()


async def _run_batch():
    recording = RecordingClient([FakeResponse({"items": [], "requested": 3, "found": 0})])
    with patch.object(mcp_mod, "_shared_client", return_value=recording):
        with patch.object(mcp_mod, "_resolve", return_value=DOMAIN):
            with patch.object(mcp_mod, "_headers", return_value={}):
                await mcp_mod.get_beliefs(node_ids=["a", "b", "c"], domain=DOMAIN)


asyncio.run(_run_batch())
assert len(calls) == 1, calls
method, url, params = calls[0]
assert url.endswith(f"/api/domains/{DOMAIN}/beliefs/batch"), url
assert params["node_ids"] == "a,b,c", params
print("OK: get_beliefs = 1 batch request")

# --- 6. get_neighborhood and get_domain_stats ---
calls.clear()


async def _run_two():
    recording = RecordingClient([
        FakeResponse({"belief": {}, "antecedents": [], "dependents": [], "depth": 2}),
        FakeResponse({"beliefs_in": 3, "beliefs_out": 1}),
    ])
    with patch.object(mcp_mod, "_shared_client", return_value=recording):
        with patch.object(mcp_mod, "_resolve", return_value=DOMAIN):
            with patch.object(mcp_mod, "_headers", return_value={}):
                await mcp_mod.get_neighborhood(node_id="b1", domain=DOMAIN, depth=2)
                await mcp_mod.get_domain_stats(domain=DOMAIN)


asyncio.run(_run_two())
assert len(calls) == 2, calls
assert calls[0][1].endswith(f"/api/domains/{DOMAIN}/beliefs/b1/neighborhood")
assert calls[0][2] == {"depth": 2}
assert calls[1][1].endswith(f"/api/domains/{DOMAIN}/stats")
print("OK: get_neighborhood + get_domain_stats single round trips")

# --- 7. list_topics is a pure read (no hidden /topics/generate write) ---
calls.clear()


async def _run_topics():
    recording = RecordingClient([FakeResponse({"items": [], "total": 0, "limit": 50, "offset": 0})])
    with patch.object(mcp_mod, "_shared_client", return_value=recording):
        with patch.object(mcp_mod, "_resolve", return_value=DOMAIN):
            with patch.object(mcp_mod, "_headers", return_value={}):
                await mcp_mod.list_topics(domain=DOMAIN)


asyncio.run(_run_topics())
assert len(calls) == 1, calls
method, url, params = calls[0]
assert method == "GET" and url.endswith(f"/api/domains/{DOMAIN}/topics"), calls
assert not any(c[1].endswith("/topics/generate") for c in calls)
topics_src = inspect.getsource(mcp_mod.list_topics)
assert "topics/generate" not in topics_src
print("OK: list_topics = pure read, no hidden write")

# --- 8. _resolve reuses pooled client ---
calls.clear()


class ResolveClient(RecordingClient):
    pass


async def _run_resolve():
    recording = ResolveClient([FakeResponse({"id": DOMAIN})])
    with patch.object(mcp_mod, "_shared_client", return_value=recording):
        with patch.object(mcp_mod, "_headers", return_value={}):
            pid = await mcp_mod._resolve("my-domain")
    return pid


pid = asyncio.run(_run_resolve())
assert pid == DOMAIN
assert len(calls) == 1
print("OK: _resolve uses pooled client")

print("\nAll MCP-layer checks passed.")
