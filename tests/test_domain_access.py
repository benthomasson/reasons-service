"""Tests for domain-level access control and organizational aggregation views."""

from unittest.mock import AsyncMock, MagicMock, patch
from uuid import uuid4

from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware

from reasons_service.auth import resolve_domain_role, verify_auth
from reasons_service.rbac import Role, UserInfo


DOMAIN_ID = "00000000-0000-0000-0000-000000000001"


def _make_domain_row(*, public=False, members_only=False, tenant_id="t1", tenant_public=False):
    """Domain row as returned by the resolve_domain_role visibility query."""
    row = MagicMock()
    row.public = public
    row.members_only = members_only
    row.tenant_id = tenant_id
    row.tenant_public = tenant_public
    return row


def _make_domain_member(role="editor"):
    m = MagicMock()
    m.role = role
    m.visible_tags = []
    m.writable_tags = []
    return m


def _make_app(user: UserInfo):
    """Create a test app with resolve_domain_role wired like app.py does."""
    from reasons_service.db.connection import get_session

    app = FastAPI()
    app.add_middleware(SessionMiddleware, secret_key="test-secret")

    @app.get(
        "/api/domains/{domain_id}/sources",
        dependencies=[Depends(resolve_domain_role)],
    )
    async def domain_sources(domain_id: str, request: Request):
        user = request.state.user
        return {"identity": user.identity, "role": user.role}

    class InjectUser(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            request.state.user = user
            return await call_next(request)

    app.add_middleware(InjectUser)
    app.dependency_overrides[verify_auth] = lambda: user
    app.dependency_overrides[get_session] = None  # set per-test
    return app


def _client(app, session):
    from reasons_service.db.connection import get_session

    app.dependency_overrides[get_session] = lambda: session
    return TestClient(app)


def _session_with(*executes):
    """AsyncMock session returning the given results in order."""
    session = AsyncMock()
    session.execute.side_effect = list(executes)
    return session


def _result(value):
    r = MagicMock()
    r.first.return_value = value
    r.scalar_one_or_none.return_value = value
    return r


# ---------------------------------------------------------------------------
# Domain-level access control (resolve_domain_role)
# ---------------------------------------------------------------------------


class TestDomainAccessControl:
    """Non-members can only reach public domains or domains in their tenant."""

    def test_member_gets_domain_role_override(self):
        """DomainMember record overrides the global role for that domain."""
        user = UserInfo(identity="alice@x.com", role=Role.READER)
        app = _make_app(user)
        member = _make_domain_member(role="editor")
        session = _session_with(
            _result(_make_domain_row()),       # domain visibility row
            _result(member),                   # DomainMember lookup
        )
        resp = _client(app, session).get(f"/api/domains/{DOMAIN_ID}/sources")
        assert resp.status_code == 200
        assert resp.json()["role"] == "editor"

    def test_same_tenant_non_member_can_read_private_domain(self):
        """A tenant member who is not a domain member can still read tenant domains."""
        user = UserInfo(identity="alice@x.com", role=Role.READER, tenant_id="t1")
        app = _make_app(user)
        session = _session_with(
            _result(_make_domain_row(public=False, tenant_id="t1")),  # domain row
            _result(None),                                        # no DomainMember
            _result(uuid4()),                                     # TenantMember of t1
        )
        resp = _client(app, session).get(f"/api/domains/{DOMAIN_ID}/sources")
        assert resp.status_code == 200
        assert resp.json()["role"] == "reader"

    def test_outsider_cannot_read_private_tenant_domain(self):
        """An authenticated user outside the tenant gets 404, not the data."""
        user = UserInfo(identity="mallory@other.com", role=Role.READER)
        app = _make_app(user)
        session = _session_with(
            _result(_make_domain_row(public=False, tenant_id="t1")),  # domain row
            _result(None),                                        # no DomainMember
            _result(None),                                        # no TenantMember
        )
        resp = _client(app, session).get(f"/api/domains/{DOMAIN_ID}/sources")
        assert resp.status_code == 404
        assert resp.json()["detail"] == "Domain not found"

    def test_public_domain_in_public_tenant_open_to_all(self):
        """Public domain in a public tenant stays readable by any authenticated user."""
        user = UserInfo(identity="anon@x.com", role=Role.READER)
        app = _make_app(user)
        session = _session_with(
            _result(_make_domain_row(public=True, tenant_id="t1", tenant_public=True)),
            _result(None),  # no DomainMember
        )
        resp = _client(app, session).get(f"/api/domains/{DOMAIN_ID}/sources")
        assert resp.status_code == 200

    def test_public_domain_in_private_tenant_requires_tenant_membership(self):
        """A public domain in a private tenant is only open to tenant members."""
        user = UserInfo(identity="mallory@other.com", role=Role.READER)
        app = _make_app(user)
        session = _session_with(
            _result(_make_domain_row(public=True, tenant_id="t1", tenant_public=False)),
            _result(None),  # no DomainMember
            _result(None),  # no TenantMember
        )
        resp = _client(app, session).get(f"/api/domains/{DOMAIN_ID}/sources")
        assert resp.status_code == 404

    def test_members_only_domain_rejects_non_member(self):
        """members_only domains reject non-members with 403 before the tenant check."""
        user = UserInfo(identity="mallory@other.com", role=Role.READER)
        app = _make_app(user)
        session = _session_with(
            _result(_make_domain_row(members_only=True, public=False, tenant_id="t1")),
            _result(None),  # no DomainMember
        )
        resp = _client(app, session).get(f"/api/domains/{DOMAIN_ID}/sources")
        assert resp.status_code == 403
        assert "not a member" in resp.json()["detail"]

    def test_admin_bypasses_domain_checks(self):
        """Global admins keep their role for any domain."""
        user = UserInfo(identity="admin@x.com", role=Role.ADMIN)
        app = _make_app(user)
        session = _session_with()
        resp = _client(app, session).get(f"/api/domains/{DOMAIN_ID}/sources")
        assert resp.status_code == 200
        assert resp.json()["role"] == "admin"

    def test_untennanted_private_domain_hidden_from_outsiders(self):
        """A private domain with no tenant is invisible to non-members."""
        user = UserInfo(identity="mallory@other.com", role=Role.READER)
        app = _make_app(user)
        session = _session_with(
            _result(_make_domain_row(public=False, tenant_id=None)),
            _result(None),  # no DomainMember
        )
        resp = _client(app, session).get(f"/api/domains/{DOMAIN_ID}/sources")
        assert resp.status_code == 404

    def test_no_domain_id_returns_user_unchanged(self):
        """Routes without a domain_id path param are unaffected."""
        user = UserInfo(identity="alice@x.com", role=Role.READER)
        app = FastAPI()
        app.add_middleware(SessionMiddleware, secret_key="test-secret")

        @app.get("/api/other", dependencies=[Depends(resolve_domain_role)])
        async def other(request_user: UserInfo = Depends(verify_auth)):
            return {"role": request_user.role}

        app.dependency_overrides[verify_auth] = lambda: user
        resp = TestClient(app).get("/api/other")
        assert resp.status_code == 200
        assert resp.json()["role"] == "reader"


# ---------------------------------------------------------------------------
# Organizational aggregation view (GET /api/tenants/{tenant_id}/domains)
# ---------------------------------------------------------------------------


def _make_tenant(tid="t1", public=False, type_="organization"):
    t = MagicMock()
    t.id = tid
    t.name = tid
    t.display_name = "Org One"
    t.type = type_
    t.public = public
    return t


def _make_agg_domain(name, tenant_id="t1", members_only=False, public=False):
    d = MagicMock()
    d.id = uuid4()
    d.name = name
    d.description = f"Domain {name}"
    d.public = public
    d.members_only = members_only
    d.tenant_id = tenant_id
    return d


def _make_tenant_app(user: UserInfo):
    """Create a test app with the tenants router and a fixed user."""
    from reasons_service.api.tenants import router as tenants_router
    from reasons_service.db.connection import get_session

    app = FastAPI()
    app.include_router(tenants_router)

    class InjectUser(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            request.state.user = user
            return await call_next(request)

    app.add_middleware(InjectUser)
    app.dependency_overrides[verify_auth] = lambda: user
    app.dependency_overrides[get_session] = None
    return app


class TestTenantDomainAggregation:
    """GET /api/tenants/{tenant_id}/domains — organizational aggregation view."""

    def test_member_gets_aggregated_counts(self):
        user = UserInfo(identity="alice@x.com", role=Role.EDITOR)
        app = _make_tenant_app(user)

        tenant = _make_tenant()
        d1 = _make_agg_domain("dom1")
        d2 = _make_agg_domain("dom2")

        tenant_result = MagicMock()
        tenant_result.scalar_one_or_none.return_value = tenant

        membership_result = MagicMock()
        membership_result.scalar_one_or_none.return_value = "tenant_admin"

        domains_result = MagicMock()
        domains_result.scalars.return_value.all.return_value = [d1, d2]

        session = AsyncMock()
        session.execute.side_effect = [tenant_result, membership_result, domains_result]
        session.scalar = AsyncMock(side_effect=[3, 2, 5, 4])

        from reasons_service.db.connection import get_session
        app.dependency_overrides[get_session] = lambda: session
        client = TestClient(app)
        with patch("reasons_service.api.tenants.rms_api.count_beliefs", return_value=7):
            resp = client.get("/api/tenants/t1/domains")

        assert resp.status_code == 200
        body = resp.json()
        assert body["your_role"] == "tenant_admin"
        items = body["items"]
        assert [i["name"] for i in items] == ["dom1", "dom2"]
        assert items[0]["source_count"] == 3
        assert items[0]["entry_count"] == 2
        assert items[0]["belief_count"] == 7
        assert items[1]["source_count"] == 5
        assert items[1]["entry_count"] == 4
        assert body["totals"] == {
            "domains": 2,
            "sources": 8,
            "entries": 6,
            "beliefs": 14,
        }

    def test_non_member_gets_404_for_private_tenant(self):
        user = UserInfo(identity="outsider@x.com", role=Role.READER)
        app = _make_tenant_app(user)

        tenant_result = MagicMock()
        tenant_result.scalar_one_or_none.return_value = _make_tenant(public=False)

        membership_result = MagicMock()
        membership_result.scalar_one_or_none.return_value = None

        session = AsyncMock()
        session.execute.side_effect = [tenant_result, membership_result]

        from reasons_service.db.connection import get_session
        app.dependency_overrides[get_session] = lambda: session
        client = TestClient(app)
        resp = client.get("/api/tenants/t1/domains")
        assert resp.status_code == 404

    def test_unknown_tenant_404(self):
        user = UserInfo(identity="alice@x.com", role=Role.EDITOR)
        app = _make_tenant_app(user)

        tenant_result = MagicMock()
        tenant_result.scalar_one_or_none.return_value = None

        session = AsyncMock()
        session.execute.return_value = tenant_result

        from reasons_service.db.connection import get_session
        app.dependency_overrides[get_session] = lambda: session
        client = TestClient(app)
        resp = client.get("/api/tenants/nope/domains")
        assert resp.status_code == 404

    def test_members_only_domains_hidden_from_non_domain_members(self):
        """members_only domains are excluded from the aggregation for non-members."""
        user = UserInfo(identity="alice@x.com", role=Role.EDITOR)
        app = _make_tenant_app(user)

        tenant = _make_tenant()
        open_domain = _make_agg_domain("open")
        restricted = _make_agg_domain("secret", members_only=True)

        tenant_result = MagicMock()
        tenant_result.scalar_one_or_none.return_value = tenant

        membership_result = MagicMock()
        membership_result.scalar_one_or_none.return_value = "editor"

        domains_result = MagicMock()
        domains_result.scalars.return_value.all.return_value = [open_domain, restricted]

        not_a_member = MagicMock()
        not_a_member.scalar_one_or_none.return_value = None

        session = AsyncMock()
        session.execute.side_effect = [tenant_result, membership_result, domains_result, not_a_member]
        session.scalar = AsyncMock(side_effect=[1, 1])

        from reasons_service.db.connection import get_session
        app.dependency_overrides[get_session] = lambda: session
        client = TestClient(app)
        with patch("reasons_service.api.tenants.rms_api.count_beliefs", return_value=2):
            resp = client.get("/api/tenants/t1/domains")

        assert resp.status_code == 200
        names = [i["name"] for i in resp.json()["items"]]
        assert names == ["open"]
        assert resp.json()["totals"]["domains"] == 1

    def test_members_only_domains_shown_to_domain_members(self):
        """Domain members still see members_only domains in the aggregation."""
        user = UserInfo(identity="alice@x.com", role=Role.EDITOR)
        app = _make_tenant_app(user)

        tenant = _make_tenant()
        restricted = _make_agg_domain("secret", members_only=True)

        tenant_result = MagicMock()
        tenant_result.scalar_one_or_none.return_value = tenant

        membership_result = MagicMock()
        membership_result.scalar_one_or_none.return_value = "editor"

        domains_result = MagicMock()
        domains_result.scalars.return_value.all.return_value = [restricted]

        is_a_member = MagicMock()
        is_a_member.scalar_one_or_none.return_value = uuid4()

        session = AsyncMock()
        session.execute.side_effect = [tenant_result, membership_result, domains_result, is_a_member]
        session.scalar = AsyncMock(side_effect=[1, 1])

        from reasons_service.db.connection import get_session
        app.dependency_overrides[get_session] = lambda: session
        client = TestClient(app)
        with patch("reasons_service.api.tenants.rms_api.count_beliefs", return_value=2):
            resp = client.get("/api/tenants/t1/domains")

        assert resp.status_code == 200
        assert [i["name"] for i in resp.json()["items"]] == ["secret"]
