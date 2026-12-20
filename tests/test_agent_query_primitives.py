"""Tests for issue #189 — agent-oriented MCP/REST query primitives.

Covers the batch get_beliefs call, the get_domain_stats call, the
get_neighborhood tool, and paginated/field-selecting list reads.
"""

import asyncio
import json
import sqlite3
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID

import pytest
from fastapi import Depends, FastAPI
from fastapi.testclient import TestClient
from starlette.middleware.base import BaseHTTPMiddleware

from reasons_service.rbac import Role, UserInfo


FAKE_DOMAIN_ID = UUID("00000000-0000-0000-0000-000000000001")
FAKE_DOMAIN_STR = str(FAKE_DOMAIN_ID)


def _make_db(tmp_path, nodes=None, justifications=None):
    """Create a reasons_lib-compatible SQLite database with justifications."""
    from reasons_lib.storage import SCHEMA

    db_path = tmp_path / str(FAKE_DOMAIN_ID) / "reasons.db"
    db_path.parent.mkdir(parents=True)
    conn = sqlite3.connect(str(db_path))
    conn.executescript(SCHEMA)
    if nodes:
        for nid, text, tv in nodes:
            conn.execute(
                "INSERT INTO nodes (id, text, truth_value) VALUES (?, ?, ?)",
                (nid, text, tv),
            )
            conn.execute(
                "INSERT INTO nodes_fts (id, text) VALUES (?, ?)",
                (nid, text),
            )
    if justifications:
        for node_id, jtype, antecedents_json in justifications:
            conn.execute(
                "INSERT INTO justifications (node_id, type, antecedents_json, outlist_json) "
                "VALUES (?, ?, ?, '[]')",
                (node_id, jtype, antecedents_json),
            )
    conn.commit()
    conn.close()
    return tmp_path


# --- rms_api.batch_show_nodes ---


class TestBatchShowNodes:
    @patch("reasons_service.rms.api.settings")
    def test_batch_returns_each_node(self, mock_settings, tmp_path):
        data_dir = _make_db(tmp_path, [
            ("b1", "Belief one", "IN"),
            ("b2", "Belief two", "OUT"),
        ])
        mock_settings.db_backend = "sqlite"
        mock_settings.data_dir = data_dir

        from reasons_service.rms.api import batch_show_nodes
        result = batch_show_nodes(FAKE_DOMAIN_ID, ["b1", "b2"])
        assert [n["id"] for n in result["items"]] == ["b1", "b2"]
        assert result["not_found"] == []

    @patch("reasons_service.rms.api.settings")
    def test_batch_reports_missing_nodes(self, mock_settings, tmp_path):
        data_dir = _make_db(tmp_path, [("b1", "Belief one", "IN")])
        mock_settings.db_backend = "sqlite"
        mock_settings.data_dir = data_dir

        from reasons_service.rms.api import batch_show_nodes
        result = batch_show_nodes(FAKE_DOMAIN_ID, ["b1", "missing"])
        assert [n["id"] for n in result["items"]] == ["b1"]
        assert result["not_found"] == ["missing"]

    @patch("reasons_service.rms.api.settings")
    def test_batch_deduplicates_ids(self, mock_settings, tmp_path):
        data_dir = _make_db(tmp_path, [("b1", "Belief one", "IN")])
        mock_settings.db_backend = "sqlite"
        mock_settings.data_dir = data_dir

        from reasons_service.rms.api import batch_show_nodes
        result = batch_show_nodes(FAKE_DOMAIN_ID, ["b1", "b1", "b1"])
        assert len(result["items"]) == 1

    @patch("reasons_service.rms.api.settings")
    def test_batch_empty_list(self, mock_settings, tmp_path):
        mock_settings.db_backend = "sqlite"
        mock_settings.data_dir = tmp_path

        from reasons_service.rms.api import batch_show_nodes
        result = batch_show_nodes(FAKE_DOMAIN_ID, [])
        assert result == {"items": [], "not_found": []}


# --- rms_api.neighborhood ---


class TestNeighborhood:
    @patch("reasons_service.rms.api.settings")
    def test_neighborhood_radius_one(self, mock_settings, tmp_path):
        data_dir = _make_db(
            tmp_path,
            nodes=[
                ("center", "Center belief", "IN"),
                ("upstream", "Upstream premise", "IN"),
                ("downstream", "Downstream conclusion", "IN"),
                ("unrelated", "Unrelated belief", "IN"),
            ],
            justifications=[
                ("center", "SL", '["upstream"]'),
                ("downstream", "SL", '["center"]'),
            ],
        )
        mock_settings.db_backend = "sqlite"
        mock_settings.data_dir = data_dir

        from reasons_service.rms.api import neighborhood
        result = neighborhood(FAKE_DOMAIN_ID, "center", radius=1)
        assert result["radius"] == 1
        assert result["node"]["id"] == "center"
        neighbor_ids = {n["id"] for n in result["neighbors"]}
        assert neighbor_ids == {"upstream", "downstream"}
        for n in result["neighbors"]:
            assert n["depth"] == 1
            assert n["truth_value"] == "IN"

    @patch("reasons_service.rms.api.settings")
    def test_neighborhood_radius_two_reaches_second_hop(self, mock_settings, tmp_path):
        data_dir = _make_db(
            tmp_path,
            nodes=[
                ("a", "Belief A", "IN"),
                ("b", "Belief B", "IN"),
                ("c", "Belief C", "IN"),
            ],
            justifications=[
                ("b", "SL", '["a"]'),
                ("c", "SL", '["b"]'),
            ],
        )
        mock_settings.db_backend = "sqlite"
        mock_settings.data_dir = data_dir

        from reasons_service.rms.api import neighborhood
        result = neighborhood(FAKE_DOMAIN_ID, "c", radius=2)
        depths = {n["id"]: n["depth"] for n in result["neighbors"]}
        assert depths["b"] == 1
        assert depths["a"] == 2

    @patch("reasons_service.rms.api.settings")
    def test_neighborhood_radius_one_excludes_second_hop(self, mock_settings, tmp_path):
        data_dir = _make_db(
            tmp_path,
            nodes=[
                ("a", "Belief A", "IN"),
                ("b", "Belief B", "IN"),
                ("c", "Belief C", "IN"),
            ],
            justifications=[
                ("b", "SL", '["a"]'),
                ("c", "SL", '["b"]'),
            ],
        )
        mock_settings.db_backend = "sqlite"
        mock_settings.data_dir = data_dir

        from reasons_service.rms.api import neighborhood
        result = neighborhood(FAKE_DOMAIN_ID, "c", radius=1)
        neighbor_ids = {n["id"] for n in result["neighbors"]}
        assert neighbor_ids == {"b"}

    @patch("reasons_service.rms.api.settings")
    def test_neighborhood_premise_has_no_neighbors(self, mock_settings, tmp_path):
        data_dir = _make_db(tmp_path, [("lonely", "A premise", "IN")])
        mock_settings.db_backend = "sqlite"
        mock_settings.data_dir = data_dir

        from reasons_service.rms.api import neighborhood
        result = neighborhood(FAKE_DOMAIN_ID, "lonely")
        assert result["neighbors"] == []
        assert result["node"]["id"] == "lonely"

    @patch("reasons_service.rms.api.settings")
    def test_neighborhood_missing_node_raises_keyerror(self, mock_settings, tmp_path):
        mock_settings.db_backend = "sqlite"
        mock_settings.data_dir = tmp_path

        from reasons_service.rms.api import neighborhood
        with pytest.raises(KeyError):
            neighborhood(FAKE_DOMAIN_ID, "missing", radius=1)


# --- REST endpoints ---


def _make_data_app(user: UserInfo):
    """App with the data router, a fixed user, and mocked DB session."""
    from reasons_service.api.data import router as data_router
    from reasons_service.auth import verify_auth_or_public
    from reasons_service.db.connection import get_session

    app = FastAPI()
    app.include_router(data_router)

    class InjectUser(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            request.state.user = user
            return await call_next(request)

    app.add_middleware(InjectUser)
    app.dependency_overrides[verify_auth_or_public] = lambda: user
    app.dependency_overrides[get_session] = lambda: AsyncMock()
    return app


READER = UserInfo(identity="reader@x.com", role=Role.READER)


class TestBatchGetEndpoint:
    def test_batch_endpoint_calls_batch_show_nodes(self):
        app = _make_data_app(READER)
        client = TestClient(app)
        payload = {"items": [{"id": "b1"}], "not_found": ["b2"]}
        with patch("reasons_service.api.data.rms_api.batch_show_nodes", return_value=payload) as m:
            resp = client.post(
                f"/api/domains/{FAKE_DOMAIN_STR}/beliefs/batch",
                json={"node_ids": ["b1", "b2"]},
            )
        assert resp.status_code == 200
        assert resp.json() == payload
        m.assert_called_once_with(FAKE_DOMAIN_ID, ["b1", "b2"], visible_to=None)

    def test_batch_endpoint_empty_request(self):
        app = _make_data_app(READER)
        client = TestClient(app)
        with patch("reasons_service.api.data.rms_api.batch_show_nodes") as m:
            resp = client.post(
                f"/api/domains/{FAKE_DOMAIN_STR}/beliefs/batch",
                json={"node_ids": []},
            )
        assert resp.status_code == 200
        assert resp.json() == {"items": [], "not_found": []}
        m.assert_not_called()

    def test_batch_endpoint_rejects_oversized_request(self):
        app = _make_data_app(READER)
        client = TestClient(app)
        with patch("reasons_service.api.data.rms_api.batch_show_nodes") as m:
            resp = client.post(
                f"/api/domains/{FAKE_DOMAIN_STR}/beliefs/batch",
                json={"node_ids": [f"b{i}" for i in range(201)]},
            )
        assert resp.status_code == 400
        m.assert_not_called()


class TestStatsEndpoint:
    def test_stats_endpoint_aggregates_counts(self):
        app = _make_data_app(READER)
        client = TestClient(app)

        def _mock_result(count):
            result = MagicMock()
            result.scalar.return_value = count
            return result

        session = AsyncMock()
        session.execute.return_value = _mock_result(7)
        app.dependency_overrides[
            __import__(
                "reasons_service.db.connection", fromlist=["get_session"]
            ).get_session
        ] = lambda: session

        with patch("reasons_service.api.data.rms_api.count_beliefs", side_effect=[5, 2, 7]) as cb, \
             patch("reasons_service.api.data.rms_api.count_nogoods", return_value=1):
            resp = client.get(f"/api/domains/{FAKE_DOMAIN_STR}/stats")
        assert resp.status_code == 200
        body = resp.json()
        assert body["beliefs"] == {"total": 7, "in": 5, "out": 2}
        assert body["sources"] == 7
        assert body["entries"] == 7
        assert body["summaries"] == 7
        assert body["topics"] == 7
        assert body["nogoods"] == 1
        assert cb.call_args_list[0].args == (FAKE_DOMAIN_ID, "IN", None)
        assert cb.call_args_list[1].args == (FAKE_DOMAIN_ID, "OUT", None)
        assert cb.call_args_list[2].args == (FAKE_DOMAIN_ID, None, None)


class TestNeighborhoodEndpoint:
    def test_neighborhood_endpoint_returns_payload(self):
        app = _make_data_app(READER)
        client = TestClient(app)
        payload = {"node": {"id": "b1"}, "neighbors": [], "radius": 1}
        with patch("reasons_service.api.data.rms_api.neighborhood", return_value=payload) as m:
            resp = client.get(
                f"/api/domains/{FAKE_DOMAIN_STR}/beliefs/b1/neighborhood",
                params={"radius": 1},
            )
        assert resp.status_code == 200
        assert resp.json() == payload
        m.assert_called_once_with(FAKE_DOMAIN_ID, "b1", 1, visible_to=None)

    def test_neighborhood_endpoint_clamps_radius(self):
        app = _make_data_app(READER)
        client = TestClient(app)
        with patch("reasons_service.api.data.rms_api.neighborhood", return_value={}) as m:
            resp = client.get(
                f"/api/domains/{FAKE_DOMAIN_STR}/beliefs/b1/neighborhood",
                params={"radius": 99},
            )
        assert resp.status_code == 200
        assert m.call_args.args[2] == 3

    def test_neighborhood_endpoint_missing_node(self):
        app = _make_data_app(READER)
        client = TestClient(app)
        with patch("reasons_service.api.data.rms_api.neighborhood", side_effect=KeyError("missing")):
            resp = client.get(
                f"/api/domains/{FAKE_DOMAIN_STR}/beliefs/missing/neighborhood",
            )
        assert resp.status_code == 200
        assert resp.json() == {"error": "Belief not found", "id": "missing"}


class TestListBeliefsFieldSelection:
    def test_fields_param_selects_subset(self):
        app = _make_data_app(READER)
        client = TestClient(app)
        nodes = [
            {"id": "b1", "text": "one", "truth_value": "IN", "source": "s"},
            {"id": "b2", "text": "two", "truth_value": "OUT", "source": "s"},
        ]
        with patch(
            "reasons_service.api.data.rms_api.list_nodes",
            return_value={"nodes": nodes, "count": 2},
        ):
            resp = client.get(
                f"/api/domains/{FAKE_DOMAIN_STR}/beliefs",
                params={"fields": "id,truth_value"},
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body["fields"] == ["id", "truth_value"]
        assert body["items"] == [
            {"id": "b1", "truth_value": "IN"},
            {"id": "b2", "truth_value": "OUT"},
        ]
        assert body["total"] == 2

    def test_no_fields_returns_full_items(self):
        app = _make_data_app(READER)
        client = TestClient(app)
        nodes = [{"id": "b1", "text": "one", "truth_value": "IN"}]
        with patch(
            "reasons_service.api.data.rms_api.list_nodes",
            return_value={"nodes": nodes, "count": 1},
        ):
            resp = client.get(f"/api/domains/{FAKE_DOMAIN_STR}/beliefs")
        assert resp.status_code == 200
        body = resp.json()
        assert body["items"] == nodes
        assert "fields" not in body

    def test_fields_param_empty_string_returns_full_items(self):
        app = _make_data_app(READER)
        client = TestClient(app)
        nodes = [{"id": "b1", "text": "one", "truth_value": "IN"}]
        with patch(
            "reasons_service.api.data.rms_api.list_nodes",
            return_value={"nodes": nodes, "count": 1},
        ):
            resp = client.get(
                f"/api/domains/{FAKE_DOMAIN_STR}/beliefs",
                params={"fields": " , "},
            )
        assert resp.status_code == 200
        body = resp.json()
        assert body["items"] == nodes
        assert "fields" not in body


# --- MCP tools ---


# MCP tools proxy to settings.mcp_base_url (default http://localhost:8000)
BASE = "http://localhost:8000"


def _fake_async_client(response_json):
    """Return an AsyncMock standing in for httpx.AsyncClient context manager."""
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = response_json
    client = AsyncMock()
    client.get.return_value = resp
    client.post.return_value = resp
    ctx = AsyncMock()
    ctx.__aenter__.return_value = client
    ctx.__aexit__.return_value = False
    return ctx, client


class TestMcpGetBeliefs:
    def test_posts_batch_request(self):
        from reasons_service.mcp import get_beliefs

        ctx, client = _fake_async_client({"items": [], "not_found": []})
        with patch("reasons_service.mcp.httpx.AsyncClient", return_value=ctx):
            result = asyncio.run(get_beliefs(["b1", "b2"], FAKE_DOMAIN_STR))
        client.post.assert_called_once_with(
            f"{BASE}/api/domains/{FAKE_DOMAIN_STR}/beliefs/batch",
            json={"node_ids": ["b1", "b2"]},
            headers={},
            timeout=120.0,
        )
        assert json.loads(result)["items"] == []

    def test_truncates_to_200_ids(self):
        from reasons_service.mcp import get_beliefs

        ctx, client = _fake_async_client({"items": [], "not_found": []})
        with patch("reasons_service.mcp.httpx.AsyncClient", return_value=ctx):
            asyncio.run(get_beliefs([f"b{i}" for i in range(300)], FAKE_DOMAIN_STR))
        sent = client.post.call_args.kwargs["json"]["node_ids"]
        assert len(sent) == 200


class TestMcpGetNeighborhood:
    def test_gets_neighborhood_with_radius(self):
        from reasons_service.mcp import get_neighborhood

        payload = {"node": {"id": "b1"}, "neighbors": [], "radius": 2}
        ctx, client = _fake_async_client(payload)
        with patch("reasons_service.mcp.httpx.AsyncClient", return_value=ctx):
            result = asyncio.run(get_neighborhood("b1", FAKE_DOMAIN_STR, radius=2))
        client.get.assert_called_once_with(
            f"{BASE}/api/domains/{FAKE_DOMAIN_STR}/beliefs/b1/neighborhood",
            params={"radius": 2},
            headers={},
            timeout=120.0,
        )
        assert json.loads(result) == payload

    def test_clamps_radius(self):
        from reasons_service.mcp import get_neighborhood

        ctx, client = _fake_async_client({})
        with patch("reasons_service.mcp.httpx.AsyncClient", return_value=ctx):
            asyncio.run(get_neighborhood("b1", FAKE_DOMAIN_STR, radius=99))
        assert client.get.call_args.kwargs["params"]["radius"] == 3


class TestMcpGetDomainStats:
    def test_gets_stats(self):
        from reasons_service.mcp import get_domain_stats

        payload = {"beliefs": {"total": 7, "in": 5, "out": 2}}
        ctx, client = _fake_async_client(payload)
        with patch("reasons_service.mcp.httpx.AsyncClient", return_value=ctx):
            result = asyncio.run(get_domain_stats(FAKE_DOMAIN_STR))
        client.get.assert_called_once_with(
            f"{BASE}/api/domains/{FAKE_DOMAIN_STR}/stats",
            headers={},
            timeout=120.0,
        )
        assert json.loads(result) == payload


class TestMcpListBeliefsFields:
    def test_forwards_fields_param(self):
        from reasons_service.mcp import list_beliefs

        ctx, client = _fake_async_client({"items": [], "total": 0})
        with patch("reasons_service.mcp.httpx.AsyncClient", return_value=ctx):
            asyncio.run(
                list_beliefs(status="IN", fields="id,text", domain=FAKE_DOMAIN_STR, limit=10, offset=0)
            )
        params = client.get.call_args.kwargs["params"]
        assert params == {"limit": 10, "offset": 0, "status": "IN", "fields": "id,text"}

    def test_omits_fields_when_empty(self):
        from reasons_service.mcp import list_beliefs

        ctx, client = _fake_async_client({"items": [], "total": 0})
        with patch("reasons_service.mcp.httpx.AsyncClient", return_value=ctx):
            asyncio.run(list_beliefs(domain=FAKE_DOMAIN_STR))
        params = client.get.call_args.kwargs["params"]
        assert params == {"limit": 50, "offset": 0}
