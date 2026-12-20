"""Tests for the new single-round-trip REST read endpoints (issue #188)."""

import uuid
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

import reasons_service.api.data as data_mod
from reasons_service.api.data import router as data_router
from tests.conftest import VALID_DOMAIN_ID

DOMAIN = uuid.UUID(VALID_DOMAIN_ID)


class FakeUser:
    visible_tags = None
    role = "admin"
    writable_tags = None
    identity = "tester@example.com"


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(data_router)

    async def _fake_user():
        return FakeUser()

    async def _fake_session():
        # In-memory sqlite with the ORM tables created on demand.
        if not getattr(_fake_session, "_engine", None):
            _fake_session._engine = create_async_engine("sqlite+aiosqlite:///:memory:")

            async def _create():
                from reasons_service.db.models import Base

                async with _fake_session._engine.begin() as conn:
                    await conn.run_sync(Base.metadata.create_all)

            import asyncio

            asyncio.run(_create())

        async with AsyncSession(_fake_session._engine, expire_on_commit=False) as session:
            yield session

    app.dependency_overrides[data_mod.verify_auth_or_public] = _fake_user
    app.dependency_overrides[data_mod.get_session] = _fake_session
    return TestClient(app)


def _node(node_id, truth_value="IN", antecedents=(), dependents=()):
    return {
        "id": node_id,
        "text": f"text of {node_id}",
        "truth_value": truth_value,
        "justifications": [
            {"type": "SL", "antecedents": list(antecedents), "outlist": [], "label": ""}
        ],
        "dependents": list(dependents),
    }


# --- /beliefs/batch ---


def test_batch_returns_found_and_error_markers(client):
    nodes = {"b1": _node("b1", antecedents=["b0"]), "b2": _node("b2")}

    def fake_show_node(domain_id, node_id, visible_to=None):
        if node_id in nodes:
            return nodes[node_id]
        if node_id == "secret":
            raise PermissionError("denied")
        raise KeyError(node_id)

    with patch.object(data_mod.rms_api, "show_node", side_effect=fake_show_node):
        resp = client.get(
            f"/api/domains/{DOMAIN}/beliefs/batch",
            params={"node_ids": "b1, b2,missing,secret"},
        )
    assert resp.status_code == 200
    body = resp.json()
    assert body["requested"] == 4
    assert body["found"] == 2
    by_id = {n["id"]: n for n in body["items"]}
    assert by_id["b1"]["truth_value"] == "IN"
    assert by_id["missing"]["error"] == "not found"
    assert by_id["secret"]["error"] == "access denied"


def test_batch_rejects_empty_ids(client):
    resp = client.get(f"/api/domains/{DOMAIN}/beliefs/batch", params={"node_ids": " , "})
    assert resp.status_code == 422


def test_batch_caps_at_max(client):
    many = ",".join(f"n{i}" for i in range(data_mod.MAX_BATCH_NODES + 1))
    resp = client.get(f"/api/domains/{DOMAIN}/beliefs/batch", params={"node_ids": many})
    assert resp.status_code == 422
    assert str(data_mod.MAX_BATCH_NODES) in resp.json()["detail"]


# --- /beliefs/{node_id}/neighborhood ---


def test_neighborhood_returns_center_and_neighbors(client):
    nodes = {
        "b1": _node("b1", antecedents=["b0"], dependents=["b2"]),
        "b0": _node("b0"),
        "b2": _node("b2"),
    }

    def fake_show_node(domain_id, node_id, visible_to=None):
        if node_id in nodes:
            return nodes[node_id]
        raise KeyError(node_id)

    with patch.object(data_mod.rms_api, "show_node", side_effect=fake_show_node):
        resp = client.get(f"/api/domains/{DOMAIN}/beliefs/b1/neighborhood", params={"depth": 2})
    assert resp.status_code == 200
    body = resp.json()
    assert body["belief"]["id"] == "b1"
    assert [a["id"] for a in body["antecedents"]] == ["b0"]
    assert [d["id"] for d in body["dependents"]] == ["b2"]
    assert body["depth"] == 2


def test_neighborhood_missing_center_returns_error_marker(client):
    with patch.object(data_mod.rms_api, "show_node", side_effect=KeyError("x")):
        resp = client.get(f"/api/domains/{DOMAIN}/beliefs/nope/neighborhood")
    assert resp.status_code == 200
    assert resp.json() == {"id": "nope", "error": "not found"}


def test_neighborhood_clamps_depth(client):
    nodes = {"b1": _node("b1")}
    with patch.object(data_mod.rms_api, "show_node", return_value=nodes["b1"]):
        resp = client.get(
            f"/api/domains/{DOMAIN}/beliefs/b1/neighborhood", params={"depth": 99}
        )
    assert resp.status_code == 200
    assert resp.json()["depth"] == data_mod.MAX_NEIGHBORHOOD_DEPTH


# --- /beliefs/{node_id}/full ---


def test_full_returns_belief_and_explanation_together(client):
    node = _node("b1")

    def fake_show(domain_id, node_id, visible_to=None):
        return node

    def fake_explain(domain_id, node_id, visible_to=None):
        return {"steps": [{"node": node_id, "truth": "IN"}]}

    with patch.object(data_mod.rms_api, "show_node", side_effect=fake_show), \
         patch.object(data_mod.rms_api, "explain_node", side_effect=fake_explain):
        resp = client.get(f"/api/domains/{DOMAIN}/beliefs/b1/full")
    assert resp.status_code == 200
    body = resp.json()
    assert body["belief"]["id"] == "b1"
    assert body["explanation"]["steps"][0]["node"] == "b1"


def test_full_missing_belief_returns_error_marker(client):
    with patch.object(data_mod.rms_api, "show_node", side_effect=KeyError("x")):
        resp = client.get(f"/api/domains/{DOMAIN}/beliefs/missing/full")
    assert resp.status_code == 200
    assert resp.json()["error"] == "not found"


# --- /stats ---


def test_stats_aggregates_counts_in_one_request(client):
    with patch.object(
        data_mod.rms_api,
        "count_beliefs",
        side_effect=lambda did, status, vt=None: {"IN": 7, "OUT": 3}.get(status, 0),
    ), patch.object(data_mod.rms_api, "count_nogoods", return_value=2):
        resp = client.get(f"/api/domains/{DOMAIN}/stats")
    assert resp.status_code == 200
    body = resp.json()
    assert body["domain_id"] == str(DOMAIN)
    assert body["beliefs_in"] == 7
    assert body["beliefs_out"] == 3
    assert body["nogoods"] == 2
    for key in ("source_count", "entry_count", "summary_count", "pending_proposals"):
        assert key in body


# --- Route ordering: literal routes before /beliefs/{node_id} ---


def test_batch_route_registered_before_dynamic_belief_route():
    paths = [getattr(r, "path", None) for r in data_router.routes]
    paths = [p for p in paths if p]
    dynamic = f"/api/domains/{{domain_id}}/beliefs/{{node_id}}"
    batch = "/api/domains/{domain_id}/beliefs/batch"
    assert paths.index(batch) < paths.index(dynamic), (
        "/beliefs/batch must be declared before /beliefs/{node_id} or it will never match"
    )
