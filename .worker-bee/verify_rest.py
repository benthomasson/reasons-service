"""Verify the new REST read endpoints via FastAPI TestClient (sqlite backend)."""

import asyncio
import json
import os
import sys
import uuid
from unittest.mock import patch

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite:///data/reasons.db")
sys.path.insert(0, "/tmp/fix-issue-da_ec5_y/repo")

DOMAIN = uuid.UUID("00000000-0000-0000-0000-000000000001")

from fastapi import FastAPI
from fastapi.testclient import TestClient

import reasons_service.api.data as data_mod
from reasons_service.api.data import router as data_router

app = FastAPI()
app.include_router(data_router)
client = TestClient(app)

# Stub auth deps so no real auth/db user lookup is needed.
class FakeUser:
    visible_tags = None
    role = "admin"
    writable_tags = None
    identity = "tester@example.com"


import reasons_service.api.data as d

async def _fake_verify_auth_or_public():
    return FakeUser()


app.dependency_overrides[d.verify_auth_or_public] = _fake_verify_auth_or_public


def fake_node(node_id, truth_value="IN", antecedents=(), dependents=()):
    return {
        "id": node_id,
        "text": f"text of {node_id}",
        "truth_value": truth_value,
        "justifications": [
            {"type": "SL", "antecedents": list(antecedents), "outlist": [], "label": ""}
        ],
        "dependents": list(dependents),
    }


# ---- /beliefs/batch ----
nodes = {
    "b1": fake_node("b1", antecedents=["b0"]),
    "b2": fake_node("b2"),
}


def fake_show_node(domain_id, node_id, visible_to=None):
    if node_id in nodes:
        return nodes[node_id]
    if node_id == "secret":
        raise PermissionError("no")
    raise KeyError(node_id)


with patch.object(d.rms_api, "show_node", side_effect=fake_show_node):
    r = client.get(f"/api/domains/{DOMAIN}/beliefs/batch", params={"node_ids": "b1, b2,missing,secret"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["requested"] == 4
    assert body["found"] == 2
    ids = {n["id"] for n in body["items"]}
    assert ids == {"b1", "b2", "missing", "secret"}
    err = {n["id"]: n for n in body["items"] if "error" in n}
    assert err["missing"]["error"] == "not found"
    assert err["secret"]["error"] == "access denied"
    print("OK: /beliefs/batch returns mixed found/error markers")

    # empty node_ids -> 422
    r = client.get(f"/api/domains/{DOMAIN}/beliefs/batch", params={"node_ids": " , "})
    assert r.status_code == 422, r.status_code
    print("OK: /beliefs/batch rejects empty id list")

    # too many ids -> 422
    many = ",".join(f"n{i}" for i in range(26))
    r = client.get(f"/api/domains/{DOMAIN}/beliefs/batch", params={"node_ids": many})
    assert r.status_code == 422, r.status_code
    assert "at most 25" in r.json()["detail"]
    print("OK: /beliefs/batch caps at MAX_BATCH_NODES=25")

    # ---- /beliefs/{id}/neighborhood ----
    r = client.get(f"/api/domains/{DOMAIN}/beliefs/b1/neighborhood")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["belief"]["id"] == "b1"
    assert [a["id"] for a in body["antecedents"]] == ["b0"] or body["antecedents"] == []
    # b0 isn't in `nodes` so it comes back as error and is skipped
    assert body["antecedents"] == []
    assert body["depth"] == 1
    print("OK: /beliefs/neighborhood handles missing antecedent gracefully")

    # with dependents and depth=2
    nodes["b1"] = fake_node("b1", antecedents=["b0"], dependents=["b2"])
    r = client.get(f"/api/domains/{DOMAIN}/beliefs/b1/neighborhood", params={"depth": 2})
    body = r.json()
    assert body["belief"]["id"] == "b1"
    assert [x["id"] for x in body["dependents"]] == ["b2"], body["dependents"]
    assert body["depth"] == 2
    print("OK: /beliefs/neighborhood returns center + dependents (depth=2)")

    # missing center -> error marker, not exception
    r = client.get(f"/api/domains/{DOMAIN}/beliefs/nope/neighborhood")
    assert r.status_code == 200
    assert r.json() == {"id": "nope", "error": "not found"}
    print("OK: /beliefs/neighborhood missing center -> error marker")

    # ---- /beliefs/{id}/full ----
    def fake_explain_node(domain_id, node_id, visible_to=None):
        return {"steps": [{"node": node_id, "truth": "IN"}]}

    with patch.object(d.rms_api, "explain_node", side_effect=fake_explain_node):
        r = client.get(f"/api/domains/{DOMAIN}/beliefs/b1/full")
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["belief"]["id"] == "b1"
        assert body["explanation"]["steps"][0]["node"] == "b1"
        print("OK: /beliefs/{id}/full returns belief+explanation in one request")

        r = client.get(f"/api/domains/{DOMAIN}/beliefs/missing/full")
        assert r.status_code == 200
        assert r.json()["error"] == "not found"
        print("OK: /beliefs/{id}/full missing node -> error marker")

# ---- /stats ----
# sqlite file db isn't creatable in this sandbox; override get_session with an
# in-memory session so the endpoint's SQL paths actually run.
import sqlalchemy
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

mem_engine = create_async_engine("sqlite+aiosqlite:///:memory:")


async def _init_mem_db():
    from reasons_service.db.models import Base

    async with mem_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


asyncio.run(_init_mem_db())


async def _fake_get_session():
    async with AsyncSession(mem_engine, expire_on_commit=False) as session:
        yield session


app.dependency_overrides[d.get_session] = _fake_get_session

with patch.object(d.rms_api, "count_beliefs", side_effect=lambda did, status, vt=None: {"IN": 7, "OUT": 3}.get(status, 0)), \
     patch.object(d.rms_api, "count_nogoods", return_value=2):
    r = client.get(f"/api/domains/{DOMAIN}/stats")
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["beliefs_in"] == 7 and body["beliefs_out"] == 3 and body["nogoods"] == 2
    assert body["domain_id"] == str(DOMAIN)
    for k in ("source_count", "entry_count", "summary_count", "pending_proposals"):
        assert k in body
    print("OK: /stats aggregate counts")

# ---- route ordering: /beliefs/batch must not be captured by /beliefs/{node_id} ----
paths = [getattr(r, "path", None) for r in data_router.routes]
paths = [p for p in paths if p]
full_prefix = "/api/domains/{domain_id}/beliefs/{node_id}"
batch_path = "/api/domains/{domain_id}/beliefs/batch"
status_path = "/api/domains/{domain_id}/beliefs/status"
assert full_prefix in paths, f"dynamic belief route missing: {paths}"
assert batch_path in paths, f"batch route missing: {paths}"
idx_batch = paths.index(batch_path)
idx_dynamic = paths.index(full_prefix)
assert idx_batch < idx_dynamic, f"batch route after dynamic route: {paths}"
assert paths.index(status_path) < idx_dynamic
print("OK: /beliefs/batch registered before /beliefs/{node_id} in the router")

print("\nAll REST-endpoint checks passed.")
