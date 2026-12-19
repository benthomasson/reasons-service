"""Tests for central domain-scoped data access (issue #131).

Domain isolation must be a runtime guarantee, not a per-endpoint convention:
a ``do_orm_execute`` listener injects ``domain_id`` criteria into every ORM
query while a scope is active, and ``scoped_text`` guards raw SQL.
"""

import asyncio
import os
from uuid import uuid4

import pytest

os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite://")

from sqlalchemy import select, update  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402
from sqlalchemy.orm import selectinload  # noqa: E402

from reasons_service.db import models  # noqa: E402
from reasons_service.db.scoping import (  # noqa: E402
    DomainScopeError,
    check_domain_scoped_sql,
    domain_scope,
    domain_scoped_models,
    get_domain_scope,
    install_domain_scoping,
    scoped_text,
    unscoped,
)

install_domain_scoping()


@pytest.fixture
def two_domain_db():
    """Async engine + session factory seeded with two domains' worth of rows."""
    domain_a, domain_b = uuid4(), uuid4()

    async def _build():
        engine = create_async_engine("sqlite+aiosqlite://")
        async with engine.begin() as conn:
            await conn.run_sync(models.Base.metadata.create_all)
        Session = async_sessionmaker(engine, expire_on_commit=False)
        async with Session() as session:
            session.add_all([
                models.Domain(id=domain_a, name="alpha", description="a"),
                models.Domain(id=domain_b, name="beta", description="b"),
                models.Source(id=uuid4(), domain_id=domain_a, slug="s-a", content="x"),
                models.Source(id=uuid4(), domain_id=domain_b, slug="s-b", content="x"),
                models.Entry(id="e-a", domain_id=domain_a, topic="t", title="A", content="x"),
                models.Entry(id="e-b", domain_id=domain_b, topic="t", title="B", content="x"),
                models.Topic(id=uuid4(), domain_id=domain_a, name="topic-a"),
                models.Topic(id=uuid4(), domain_id=domain_b, name="topic-b"),
                models.Proposal(id=uuid4(), domain_id=domain_a, proposal_type="add",
                                proposed_by="x@y", status="pending"),
                models.Proposal(id=uuid4(), domain_id=domain_b, proposal_type="add",
                                proposed_by="x@y", status="pending"),
            ])
            await session.commit()
        return engine, Session

    engine, Session = asyncio.run(_build())
    yield engine, Session, domain_a, domain_b
    asyncio.run(engine.dispose())


# ---------------------------------------------------------------------------
# Scope bookkeeping
# ---------------------------------------------------------------------------


class TestScopeBookkeeping:
    def test_no_scope_by_default(self):
        assert get_domain_scope() is None

    def test_domain_scope_context_manager(self):
        d = uuid4()
        with domain_scope(d):
            assert get_domain_scope() == d
        assert get_domain_scope() is None

    def test_unscoped_suspends_scope(self):
        d = uuid4()
        with domain_scope(d):
            with unscoped():
                assert get_domain_scope() is None
            assert get_domain_scope() == d

    def test_scope_accepts_string_ids(self):
        d = uuid4()
        with domain_scope(str(d)):
            assert get_domain_scope() == d


# ---------------------------------------------------------------------------
# Automatic ORM scoping — the core of the fix
# ---------------------------------------------------------------------------


class TestAutomaticOrmScoping:
    def test_bare_select_is_scoped(self, two_domain_db):
        """A handler that forgets the domain_id predicate still can't leak."""
        _, Session, domain_a, _ = two_domain_db

        async def run():
            async with Session() as session:
                with domain_scope(domain_a):
                    return (await session.execute(select(models.Source))).scalars().all()

        rows = asyncio.run(run())
        assert [r.slug for r in rows] == ["s-a"]

    def test_scoping_applies_per_model(self, two_domain_db):
        _, Session, domain_a, domain_b = two_domain_db

        async def run(domain_id):
            async with Session() as session:
                with domain_scope(domain_id):
                    return (await session.execute(select(models.Entry))).scalars().all()

        entries_a = asyncio.run(run(domain_a))
        entries_b = asyncio.run(run(domain_b))
        assert [e.id for e in entries_a] == ["e-a"]
        assert [e.id for e in entries_b] == ["e-b"]

    def test_explicit_predicate_combined_with_scope(self, two_domain_db):
        """Hand-written predicates AND with the injected criteria — no leak."""
        _, Session, domain_a, _ = two_domain_db

        async def run():
            async with Session() as session:
                with domain_scope(domain_a):
                    return (await session.execute(
                        select(models.Source).where(models.Source.slug == "s-b")
                    )).scalars().all()

        assert asyncio.run(run()) == []

    def test_relationship_loads_are_scoped(self, two_domain_db):
        _, Session, domain_a, _ = two_domain_db

        async def run():
            async with Session() as session:
                with domain_scope(domain_a):
                    return (await session.execute(
                        select(models.Entry).options(selectinload(models.Entry.sources))
                    )).scalars().all()

        entries = asyncio.run(run())
        for e in entries:
            assert all(s.domain_id == domain_a for s in e.sources)

    def test_orm_bulk_update_is_scoped(self, two_domain_db):
        _, Session, domain_a, _ = two_domain_db

        async def run():
            async with Session() as session:
                with domain_scope(domain_a):
                    await session.execute(update(models.Source).values(word_count=42))
                    await session.commit()
            async with Session() as session:
                return dict((await session.execute(
                    select(models.Source.slug, models.Source.word_count)
                )).all())

        counts = asyncio.run(run())
        assert counts["s-a"] == 42
        assert counts["s-b"] is None

    def test_no_scope_sees_everything(self, two_domain_db):
        """Cross-domain endpoints (domain listing, audit) keep working."""
        _, Session, _, _ = two_domain_db

        async def run():
            async with Session() as session:
                return (await session.execute(select(models.Source))).scalars().all()

        assert len(asyncio.run(run())) == 2

    def test_proposals_are_scoped(self, two_domain_db):
        _, Session, domain_b, _ = two_domain_db

        async def run():
            async with Session() as session:
                with domain_scope(domain_b):
                    return (await session.execute(select(models.Proposal))).scalars().all()

        proposals = asyncio.run(run())
        assert len(proposals) == 1
        assert proposals[0].domain_id == domain_b


# ---------------------------------------------------------------------------
# Model registry
# ---------------------------------------------------------------------------


class TestModelRegistry:
    def test_registry_covers_domain_scoped_tables(self):
        names = {m.__tablename__ for m in domain_scoped_models()}
        assert {
            "domain_members", "sources", "entries", "summaries", "nogoods",
            "assessments", "proposals", "source_chunks", "topics", "tasks",
            "chat_conversations",
        } <= names

    def test_registry_excludes_domains_table(self):
        assert "domains" not in {m.__tablename__ for m in domain_scoped_models()}

    def test_install_is_idempotent(self):
        install_domain_scoping()
        install_domain_scoping()


# ---------------------------------------------------------------------------
# Raw SQL guard
# ---------------------------------------------------------------------------


class TestRawSqlGuard:
    def test_rejects_unscoped_statement(self):
        with domain_scope(uuid4()):
            with pytest.raises(DomainScopeError):
                check_domain_scoped_sql("SELECT id FROM entries WHERE title = :t")

    def test_rejects_unscoped_delete(self):
        with domain_scope(uuid4()):
            with pytest.raises(DomainScopeError):
                scoped_text("DELETE FROM sources WHERE slug = :s")

    def test_accepts_scoped_statement(self):
        with domain_scope(uuid4()):
            check_domain_scoped_sql(
                "SELECT id FROM entries WHERE domain_id = :pid AND title = :t"
            )

    def test_ignores_non_scoped_tables(self):
        with domain_scope(uuid4()):
            check_domain_scoped_sql("SELECT * FROM users WHERE email = :e")

    def test_inactive_without_scope(self):
        # Admin/audit paths that never activate a scope are unaffected.
        check_domain_scoped_sql("SELECT id FROM entries")


# ---------------------------------------------------------------------------
# FastAPI dependency wiring
# ---------------------------------------------------------------------------


class TestRequireDomainScopeDependency:
    def _make_app(self, Session):
        from fastapi import APIRouter, Depends, FastAPI
        from reasons_service.db.scoping import require_domain_scope

        app = FastAPI()
        careless = APIRouter(prefix="/api/domains/{domain_id}")

        # Deliberately sloppy handler: no domain_id predicate anywhere.
        @careless.get("/sources")
        async def list_sources(domain_id, session=Depends(lambda: Session())):
            rows = (await session.execute(select(models.Source))).scalars().all()
            return {"slugs": [r.slug for r in rows]}

        app.include_router(
            careless, dependencies=[Depends(require_domain_scope)]
        )
        return app

    def test_router_level_dependency_scopes_handler(self, two_domain_db):
        from fastapi.testclient import TestClient

        _, Session, domain_a, domain_b = two_domain_db
        app = self._make_app(Session)
        client = TestClient(app)

        r = client.get(f"/api/domains/{domain_a}/sources")
        assert r.status_code == 200
        assert r.json()["slugs"] == ["s-a"]

        r = client.get(f"/api/domains/{domain_b}/sources")
        assert r.status_code == 200
        assert r.json()["slugs"] == ["s-b"]

    def test_invalid_domain_id_returns_404(self, two_domain_db):
        from fastapi.testclient import TestClient

        _, Session, _, _ = two_domain_db
        app = self._make_app(Session)
        client = TestClient(app)
        assert client.get("/api/domains/not-a-uuid/sources").status_code == 404
