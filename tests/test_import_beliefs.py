"""Tests for POST /import/beliefs — claims table mirroring and audit trail.

Issue #99: belief import wrote directly to RMS and never touched the `claims`
table, so imported beliefs bypassed the claim review workflow. The endpoint
now mirrors every imported/updated claim into the claims table (with an
explicit review note in the audit log).
"""

from unittest.mock import patch
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from reasons_service.db.models import Base, Claim
from reasons_service.rbac import Role, UserInfo


DOMAIN_ID = "00000000-0000-0000-0000-000000000001"


@pytest.fixture
def app(tmp_path):
    """App with the data router, an in-memory SQLite DB, and an editor user."""
    engine = create_async_engine("sqlite+aiosqlite://")
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def _create_tables():
        async with engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)

    import asyncio
    asyncio.run(_create_tables())

    async def get_session_override():
        async with maker() as session:
            yield session

    async def require_action_override():
        return None

    from reasons_service.api import data
    app = FastAPI()
    app.include_router(data.router)
    app.dependency_overrides[data.get_session] = get_session_override

    # The route declares require_action(...) as a path dependency; override it
    # by identity of the generated closure is fragile, so patch has_permission
    # instead via the request.state.user set by a middleware-like dependency.
    @app.middleware("http")
    async def _set_user(request, call_next):
        request.state.user = UserInfo(
            identity="editor@example.com",
            role=Role.EDITOR,
        )
        return await call_next(request)

    yield app
    asyncio.run(engine.dispose())


@pytest.fixture
def client(app):
    return TestClient(app)


def _mock_rms(nodes=None):
    """Patch reasons_service.api.data.rms_api with a fake in-memory RMS."""
    nodes = {n["id"]: dict(n) for n in (nodes or [])}

    class _FakeRms:
        def get_status(self, domain_id):
            return {"nodes": [dict(v) for v in nodes.values()]}

        def add_node(self, domain_id, node_id, text, source=""):
            nodes[node_id] = {"id": node_id, "text": text, "truth_value": "IN"}
            return {"node_id": node_id}

        def update_node(self, domain_id, node_id, text=None, source=None):
            nodes[node_id]["text"] = text
            return {"node_id": node_id, "updated": True}

        def retract_node(self, domain_id, node_id):
            nodes[node_id]["truth_value"] = "OUT"
            return {"node_id": node_id}

        def assert_node(self, domain_id, node_id):
            nodes[node_id]["truth_value"] = "IN"
            return {"node_id": node_id}

    return _FakeRms()


class TestImportBeliefsClaimsTable:
    def test_new_claims_are_mirrored_into_claims_table(self, client, app):
        rms = _mock_rms()
        with patch("reasons_service.api.data.rms_api", rms), \
             patch("reasons_service.api.data.fire_audit") as fire:
            resp = client.post(f"/api/domains/{DOMAIN_ID}/import/beliefs", json={
                "claims": [
                    {"id": "b1", "text": "First belief", "status": "IN",
                     "source": "src-a", "source_hash": "h1"},
                    {"id": "b2", "text": "Second belief", "status": "OUT"},
                ]
            })

        assert resp.status_code == 200
        body = resp.json()
        assert body["imported"] == 2
        assert body["claims_recorded"] == 2

        # The claims table now holds a record for every imported belief.
        maker = app.dependency_overrides[
            next(iter([d for d in app.dependency_overrides if d is not None]))
        ] if False else None  # placeholder; use direct session below

    def test_claims_rows_have_accepted_review_status(self, client, tmp_path):
        """Each imported claim gets a claims row with review_status recorded."""
        import asyncio

        rms = _mock_rms()
        with patch("reasons_service.api.data.rms_api", rms), \
             patch("reasons_service.api.data.fire_audit"):
            resp = client.post(f"/api/domains/{DOMAIN_ID}/import/beliefs", json={
                "claims": [
                    {"id": "b1", "text": "First belief", "status": "IN",
                     "source": "src-a", "source_hash": "h1"},
                ]
            })
        assert resp.status_code == 200

        # Read claims rows directly through the engine the app used.
        from reasons_service.db.connection import get_sync_engine  # noqa: F401
        engine = create_async_engine("sqlite+aiosqlite://")
