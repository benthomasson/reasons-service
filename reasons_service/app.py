"""FastAPI application — API + web UI for reasons-service."""

import asyncio
import json
import logging
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import UUID

import uvicorn
from fastapi import FastAPI, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from sqlalchemy import func, select, text as sa_text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.sessions import SessionMiddleware
from uvicorn.middleware.proxy_headers import ProxyHeadersMiddleware

from reasons_service.api import api_keys, audit as audit_api, domains, data, ask, public, tenants, personas, tasks as tasks_api
from reasons_service.chat import router as chat_router
from reasons_service.auth import router as auth_router, security, verify_auth, verify_auth_or_public, verify_auth_web, resolve_domain_role, _LoginRedirect
from reasons_service.ratelimit import require_rate_limit
from fastapi.security import HTTPAuthorizationCredentials
from reasons_service.config import settings
from reasons_service.db.connection import get_session, init_db
from reasons_service.db.models import Assessment, Entry, Domain, Proposal, Source, Summary, Tenant, TenantMember, entry_sources
from reasons_service.rbac import Role, UserInfo
from reasons_service.audit import audit_log, drain as drain_audit, fire_audit
from reasons_service.mcp import mcp as mcp_server
from reasons_service.rms import api as rms_api



_mcp_http_app = mcp_server.streamable_http_app()

logger = logging.getLogger(__name__)


@asynccontextmanager
async def lifespan(app):
    """Create SQLite tables on startup (no-op for PostgreSQL)."""
    init_db()
    # Purge expired MCP access tokens
    import time
    from sqlalchemy import delete
    from reasons_service.db.models import McpAccessToken
    from reasons_service.db.connection import async_session
    async with async_session() as session:
        await session.execute(
            delete(McpAccessToken).where(McpAccessToken.expires_at <= int(time.time()))
        )
        await session.commit()
    async with mcp_server._session_manager.run():
        yield
    await drain_audit()

app = FastAPI(title="Reasons Service", version="0.1.0", lifespan=lifespan)

# Trust X-Forwarded-Proto/For from reverse proxies (OpenShift router, etc.)
app.add_middleware(ProxyHeadersMiddleware, trusted_hosts=["127.0.0.1", "::1", "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"])
# Session middleware for OAuth cookie sessions
app.add_middleware(SessionMiddleware, secret_key=settings.secret_key)


@app.middleware("http")
async def set_default_user(request: Request, call_next):
    """Ensure request.state.user always exists for templates."""
    request.state.user = None
    return await call_next(request)


@app.middleware("http")
async def inject_rate_limit_headers(request: Request, call_next):
    response = await call_next(request)
    headers = getattr(request.state, "rate_limit_headers", None)
    if headers:
        for k, v in headers.items():
            response.headers[k] = v
    return response

# OAuth setup (optional — disabled when credentials not set)
oauth = None
if settings.google_client_id and settings.google_client_secret:
    if settings.secret_key == "dev-insecure-key":
        import warnings
        warnings.warn(
            "SECRET_KEY is set to the default insecure value. "
            "Set SECRET_KEY to a random string for production use.",
            stacklevel=1,
        )
    from authlib.integrations.starlette_client import OAuth

    oauth = OAuth()
    oauth.register(
        name="google",
        client_id=settings.google_client_id,
        client_secret=settings.google_client_secret,
        server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
        client_kwargs={"scope": "openid email profile"},
    )

# Startup auth configuration check — flag the case where no auth method is
# configured so a deployment can't silently expose the dev fallback.
if not settings.google_client_id and not settings.api_key:
    if settings.development_mode:
        logger.warning(
            "DEVELOPMENT_MODE is enabled and no auth is configured "
            "(GOOGLE_CLIENT_ID and REASONS_SERVICE_API_KEY are unset). "
            "Every request will be authenticated as identity='dev' with FULL "
            "ADMIN privileges. This is intended for local development only."
        )
    else:
        logger.warning(
            "No auth is configured (GOOGLE_CLIENT_ID and "
            "REASONS_SERVICE_API_KEY are unset) and DEVELOPMENT_MODE is not "
            "enabled. Unauthenticated requests will be rejected with 401. "
            "Set DEVELOPMENT_MODE=true to explicitly enable the local "
            "development fallback (anonymous admin access)."
        )


@app.exception_handler(_LoginRedirect)
async def login_redirect_handler(request: Request, exc: _LoginRedirect):
    if settings.hub_mode:
        return RedirectResponse(url="/")
    return RedirectResponse(url="/login")


def _open_fds() -> dict:
    """Return open file descriptor count and limit."""
    import os
    import resource
    try:
        count = len(os.listdir("/dev/fd"))
    except OSError:
        try:
            count = len(os.listdir(f"/proc/{os.getpid()}/fd"))
        except OSError:
            count = -1
    soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
    return {"open": count, "limit_soft": soft, "limit_hard": hard}


@app.get("/health")
async def health():
    return {"status": "ok", "llm": settings.llm_enabled, "fds": _open_fds()}


@app.get("/robots.txt", response_class=PlainTextResponse)
async def robots_txt():
    return PlainTextResponse(
        "User-agent: *\nAllow: /\nDisallow: /api/\nDisallow: /domains/\n",
        media_type="text/plain",
    )


# Auth routes (login/callback/logout — disabled in hub mode)
if not settings.hub_mode:
    app.include_router(auth_router)


@app.get("/api/version", dependencies=[Depends(verify_auth)])
async def version():
    from reasons_service import __version__, _resolve_git_hash
    return {"version": __version__, "git_hash": _resolve_git_hash()}


@app.get("/healthz")
async def healthz():
    """Liveness probe — confirms the process is running."""
    return {"status": "ok"}


@app.get("/readyz")
async def readyz(session: AsyncSession = Depends(get_session)):
    """Readiness probe — confirms the database is reachable."""
    try:
        await session.execute(sa_text("SELECT 1"))
        return {"status": "ready"}
    except Exception:
        from fastapi.responses import JSONResponse
        return JSONResponse({"status": "not ready"}, status_code=503)


# Public domain name resolution (must be before domains.router to avoid
# /api/domains/{domain_id} matching "resolve" as a domain_id)
@app.get("/api/domains/resolve")
async def resolve_domain_name(
    name: str,
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    session: AsyncSession = Depends(get_session),
):
    """Resolve a domain name to its ID. No auth needed for public domains."""
    # Try public domain from public tenant first (no auth required)
    result = await session.execute(
        select(Domain.id, Domain.public, Domain.members_only)
        .join(Tenant, Domain.tenant_id == Tenant.id)
        .where(Domain.name == name, Domain.public == True, Tenant.public == True)
    )
    row = result.first()
    if row:
        return {"id": str(row.id), "name": name, "public": True}
    # Private domain — require auth, scope to user's tenants
    user = await verify_auth(request, credentials, session)
    if user.role == Role.ADMIN or user.identity in ("api", "dev"):
        result = await session.execute(
            select(Domain.id, Domain.public, Domain.members_only).where(Domain.name == name)
        )
    else:
        user_tenant_ids = select(TenantMember.tenant_id).where(
            TenantMember.user_email == user.identity
        ).scalar_subquery()
        result = await session.execute(
            select(Domain.id, Domain.public, Domain.members_only)
            .where(Domain.name == name, Domain.tenant_id.in_(user_tenant_ids))
        )
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail=f"Domain '{name}' not found")
    if row.members_only and user.role != Role.ADMIN and user.identity not in ("api", "dev"):
        from reasons_service.db.models import DomainMember
        member = await session.execute(
            select(DomainMember).where(
                DomainMember.domain_id == row.id,
                DomainMember.user_email == user.identity,
            )
        )
        if not member.scalar_one_or_none():
            raise HTTPException(status_code=403, detail="You are not a member of this domain")
    return {"id": str(row.id), "name": name, "public": row.public}

# Public domain views (no auth — gated by domain.public flag)
app.include_router(public.landing_router, dependencies=[Depends(require_rate_limit("default"))])
app.include_router(public.router, dependencies=[Depends(require_rate_limit("default"))])

# API routes (protected by auth)
app.include_router(domains.router, dependencies=[Depends(verify_auth), Depends(resolve_domain_role), Depends(require_rate_limit("default"))])
app.include_router(data.router, dependencies=[Depends(verify_auth_or_public), Depends(resolve_domain_role), Depends(require_rate_limit("default"))])
app.include_router(data.tag_router, dependencies=[Depends(verify_auth), Depends(require_rate_limit("default"))])

app.include_router(ask.router, dependencies=[Depends(verify_auth_or_public), Depends(resolve_domain_role), Depends(require_rate_limit("search"))])
app.include_router(audit_api.router, dependencies=[Depends(require_rate_limit("default"))])
app.include_router(tenants.router, dependencies=[Depends(require_rate_limit("default"))])
app.include_router(personas.router, dependencies=[Depends(verify_auth), Depends(require_rate_limit("default"))])
app.include_router(tasks_api.router, dependencies=[Depends(verify_auth), Depends(require_rate_limit("default"))])
app.include_router(api_keys.router, dependencies=[Depends(verify_auth), Depends(require_rate_limit("default"))])
app.include_router(chat_router)

# MCP OAuth discovery routes (RFC 9728 + RFC 8414)
# Must be on the parent app — MCP clients look for these at the domain root,
# not under the /mcp mount prefix.
if settings.google_client_id and settings.google_client_secret:
    from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions
    from mcp.shared.auth import OAuthMetadata, ProtectedResourceMetadata
    from fastapi.responses import JSONResponse as _JSONResponse

    def _prm_response():
        issuer = settings.mcp_issuer_url
        return ProtectedResourceMetadata(
            resource=issuer,
            authorization_servers=[issuer],
        ).model_dump(mode="json", exclude_none=True)

    def _asm_response():
        issuer = settings.mcp_issuer_url.rstrip("/")
        return OAuthMetadata(
            issuer=issuer,
            authorization_endpoint=f"{issuer}/authorize",
            token_endpoint=f"{issuer}/token",
            registration_endpoint=f"{issuer}/register",
            response_types_supported=["code"],
            grant_types_supported=["authorization_code", "refresh_token"],
            token_endpoint_auth_methods_supported=["client_secret_post", "client_secret_basic"],
            code_challenge_methods_supported=["S256"],
        ).model_dump(mode="json", exclude_none=True)

    # Register at all paths clients may try (WWW-Authenticate hint, path-based, root)
    @app.get("/.well-known/oauth-protected-resource/mcp/mcp")
    async def mcp_prm_full():
        return _prm_response()

    @app.get("/.well-known/oauth-protected-resource/mcp")
    async def mcp_prm_short():
        return _prm_response()

    @app.get("/.well-known/oauth-protected-resource")
    async def mcp_prm_root():
        return _prm_response()

    @app.get("/.well-known/oauth-authorization-server/mcp")
    async def mcp_asm_path():
        return _asm_response()

    @app.get("/.well-known/oauth-authorization-server")
    async def mcp_asm_root():
        return _asm_response()

# MCP server (streamable HTTP at /mcp)
app.mount("/mcp", _mcp_http_app)


@app.middleware("http")
async def mcp_trailing_slash(request: Request, call_next):
    """Rewrite /mcp to /mcp/ internally to avoid Starlette's 307 redirect."""
    if request.url.path == "/mcp":
        request.scope["path"] = "/mcp/"
    return await call_next(request)

# Static files (CSS, JS, images)
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")

# Templates
templates = Jinja2Templates(directory=str(Path(__file__).parent / "templates"))
templates.env.globals["llm_enabled"] = settings.llm_enabled
templates.env.globals["hub_mode"] = settings.hub_mode
from reasons_service import __version__
templates.env.globals["version"] = __version__


# --- Web UI Routes ---


@app.get("/guide", response_class=HTMLResponse)
async def guide(request: Request):
    """Getting started guide — connecting Claude Code and Claude Desktop."""
    return templates.TemplateResponse(request, "guide.html", {
        "mcp_url": settings.mcp_issuer_url,
    })


@app.get("/chat", response_class=HTMLResponse)
async def chat_page(request: Request):
    """Chat UI — conversational interface to domain knowledge."""
    return templates.TemplateResponse(request, "chat.html")


@app.get("/feed", response_class=HTMLResponse)
async def feed_page(request: Request):
    """Feed UI — browse domain beliefs with infinite scroll."""
    return templates.TemplateResponse(request, "feed.html")


@app.get("/", response_class=HTMLResponse)
async def home(request: Request, session: AsyncSession = Depends(get_session)):
    """Public landing page — lists public domains, links to login."""
    result = await session.execute(
        select(Domain)
        .join(Tenant, Domain.tenant_id == Tenant.id)
        .where(Domain.public == True, Tenant.public == True)
        .order_by(Domain.name)
    )
    domain_list = result.scalars().all()
    public_domains = []
    for d in domain_list:
        belief_count = await asyncio.to_thread(rms_api.count_beliefs, d.id, "IN")
        public_domains.append({
            "name": d.name,
            "description": d.description,
            "belief_count": belief_count,
        })
    return templates.TemplateResponse(request, "home.html", {
        "public_domains": public_domains,
        "mcp_url": settings.mcp_issuer_url,
    })


if not settings.hub_mode:
    @app.get("/domains", response_class=HTMLResponse)
    async def domains_list(request: Request, _user: UserInfo = Depends(verify_auth_web), session: AsyncSession = Depends(get_session)):
        """Authenticated domains list page."""
        from reasons_service.db.models import DomainMember
        if _user.role == Role.ADMIN or _user.identity in ("api", "dev"):
            query = select(Domain)
        else:
            user_tenant_ids = select(TenantMember.tenant_id).where(
                TenantMember.user_email == _user.identity
            ).scalar_subquery()
            query = (
                select(Domain)
                .outerjoin(Tenant, Domain.tenant_id == Tenant.id)
                .where(
                    (Domain.tenant_id.in_(user_tenant_ids))
                    | ((Tenant.public == True) & (Domain.public == True))
                )
            )
        result = await session.execute(query.order_by(Domain.created_at.desc()))
        all_domains = result.scalars().all()

        tenant_cache = {}
        domains_with_stats = []
        for d in all_domains:
            if d.members_only and _user.role != Role.ADMIN and _user.identity not in ("api", "dev"):
                member = await session.execute(
                    select(DomainMember).where(
                        DomainMember.domain_id == d.id,
                        DomainMember.user_email == _user.identity,
                    )
                )
                if not member.scalar_one_or_none():
                    continue
            source_count = await session.scalar(
                select(func.count()).select_from(Source).where(Source.domain_id == d.id)
            )
            entry_count = await session.scalar(
                select(func.count()).select_from(Entry).where(Entry.domain_id == d.id)
            )
            summary_count = await session.scalar(
                select(func.count()).select_from(Summary).where(Summary.domain_id == d.id)
            )
            belief_count = await asyncio.to_thread(rms_api.count_beliefs, d.id, "IN")
            tenant_info = None
            if d.tenant_id:
                if d.tenant_id not in tenant_cache:
                    t_result = await session.execute(select(Tenant).where(Tenant.id == d.tenant_id))
                    t = t_result.scalar_one_or_none()
                    tenant_cache[d.tenant_id] = {"id": t.id, "name": t.name, "display_name": t.display_name, "type": t.type} if t else None
                tenant_info = tenant_cache[d.tenant_id]
            domains_with_stats.append({
                "id": d.id,
                "name": d.name,
                "description": d.description,
                "source_count": source_count or 0,
                "entry_count": entry_count or 0,
                "summary_count": summary_count or 0,
                "belief_count": belief_count or 0,
                "tenant": tenant_info,
            })

        user_tenants_result = await session.execute(
            select(Tenant)
            .join(TenantMember, TenantMember.tenant_id == Tenant.id)
            .where(TenantMember.user_email == _user.identity)
        )
        user_tenants = [
            {"id": t.id, "name": t.name, "display_name": t.display_name, "type": t.type}
            for t in user_tenants_result.scalars().all()
        ]

        return templates.TemplateResponse(request, "domains/list.html", {
            "domains": domains_with_stats,
            "user_tenants": user_tenants,
        })

    @app.get("/domains/new", response_class=HTMLResponse)
    async def new_domain_form(request: Request, _user: UserInfo = Depends(verify_auth_web), session: AsyncSession = Depends(get_session)):
        user_tenants_result = await session.execute(
            select(Tenant)
            .join(TenantMember, TenantMember.tenant_id == Tenant.id)
            .where(TenantMember.user_email == _user.identity)
        )
        user_tenants = [
            {"id": t.id, "name": t.name, "display_name": t.display_name, "type": t.type}
            for t in user_tenants_result.scalars().all()
        ]
        return templates.TemplateResponse(request, "domains/create.html", {
            "user_tenants": user_tenants,
            "default_tenant_id": _user.tenant_id,
        })

    @app.post("/domains/new")
    async def create_domain_form(
        request: Request,
        name: str = Form(...),
        description: str = Form(...),
        tenant_id: str = Form(""),
        _user: UserInfo = Depends(verify_auth_web),
        session: AsyncSession = Depends(get_session),
    ):
        from reasons_service.db.models import DomainMember
        chosen_tenant_id = tenant_id or _user.tenant_id
        if chosen_tenant_id and _user.role != Role.ADMIN and _user.identity not in ("api", "dev"):
            membership = await session.execute(
                select(TenantMember).where(
                    TenantMember.tenant_id == chosen_tenant_id,
                    TenantMember.user_email == _user.identity,
                )
            )
            if not membership.scalar_one_or_none():
                raise HTTPException(status_code=403, detail="Not a member of that tenant")
        domain_obj = Domain(name=name, description=description, tenant_id=chosen_tenant_id)
        session.add(domain_obj)
        await session.flush()
        if _user.identity not in ("api", "dev", "public"):
            session.add(DomainMember(
                domain_id=domain_obj.id,
                user_email=_user.identity,
                role="admin",
            ))
        await session.commit()
        await session.refresh(domain_obj)
        fire_audit(audit_log(
            actor=_user.identity,
            action="domain.create",
            resource_type="domain",
            resource_id=str(domain_obj.id),
            domain_id=domain_obj.id,
            after_state={"name": name, "description": description},
        ))
        return RedirectResponse(f"/domains/{domain_obj.id}", status_code=303)


@app.get("/domains/{domain_id}", response_class=HTMLResponse)
async def domain_detail(
    request: Request,
    domain_id: UUID,
    _user: UserInfo = Depends(verify_auth_web),
    session: AsyncSession = Depends(get_session),
):
    result = await session.execute(select(Domain).where(Domain.id == domain_id))
    domain_obj = result.scalar_one_or_none()
    if not domain_obj:
        return HTMLResponse("Domain not found", status_code=404)

    stats = {
        "sources": await session.scalar(
            select(func.count()).select_from(Source).where(Source.domain_id == domain_id)
        ) or 0,
        "entries": await session.scalar(
            select(func.count()).select_from(Entry).where(Entry.domain_id == domain_id)
        ) or 0,
        "summaries": await session.scalar(
            select(func.count()).select_from(Summary).where(Summary.domain_id == domain_id)
        ) or 0,
        "beliefs": await asyncio.to_thread(rms_api.count_beliefs, domain_id, "IN"),
        "nogoods": await asyncio.to_thread(rms_api.count_nogoods, domain_id),
        "assessments": await session.scalar(
            select(func.count()).select_from(Assessment).where(Assessment.domain_id == domain_id)
        ) or 0,
        "proposals": await session.scalar(
            select(func.count()).select_from(Proposal).where(
                Proposal.domain_id == domain_id, Proposal.status == "pending"
            )
        ) or 0,
    }

    entry_result = await session.execute(
        select(Entry.id, Entry.topic, Entry.title, Entry.created_at)
        .where(Entry.domain_id == domain_id)
        .order_by(Entry.created_at.desc())
        .limit(10)
    )
    entries = [dict(r._mapping) for r in entry_result.all()]
    for e in entries:
        e["created_at"] = e["created_at"].isoformat() if e["created_at"] else ""

    tenant_info = None
    if domain_obj.tenant_id:
        t_result = await session.execute(select(Tenant).where(Tenant.id == domain_obj.tenant_id))
        t = t_result.scalar_one_or_none()
        if t:
            tenant_info = {"id": t.id, "name": t.name, "display_name": t.display_name, "type": t.type}

    return templates.TemplateResponse(request, "domains/detail.html", {
        "domain": {"id": domain_id, "name": domain_obj.name, "description": domain_obj.description},
        "stats": stats,
        "entries": entries,
        "tenant": tenant_info,
    })


@app.get("/domains/{domain_id}/proposals", response_class=HTMLResponse)
async def proposals_list(
    request: Request,
    domain_id: UUID,
    status: str = "pending",
    _user: UserInfo = Depends(verify_auth_web),
    session: AsyncSession = Depends(get_session),
):
    result = await session.execute(select(Domain).where(Domain.id == domain_id))
    domain_obj = result.scalar_one_or_none()
    if not domain_obj:
        return HTMLResponse("Domain not found", status_code=404)

    q = select(Proposal).where(Proposal.domain_id == domain_id)
    if status:
        q = q.where(Proposal.status == status)
    result = await session.execute(q.order_by(Proposal.created_at.desc()))
    proposals = result.scalars().all()

    counts = {
        "pending": await session.scalar(
            select(func.count()).select_from(Proposal).where(
                Proposal.domain_id == domain_id, Proposal.status == "pending"
            )
        ) or 0,
        "approved": await session.scalar(
            select(func.count()).select_from(Proposal).where(
                Proposal.domain_id == domain_id, Proposal.status == "approved"
            )
        ) or 0,
        "rejected": await session.scalar(
            select(func.count()).select_from(Proposal).where(
                Proposal.domain_id == domain_id, Proposal.status == "rejected"
            )
        ) or 0,
    }
    counts["total"] = counts["pending"] + counts["approved"] + counts["rejected"]

    return templates.TemplateResponse(request, "proposals/list.html", {
        "domain": {"id": domain_id, "name": domain_obj.name},
        "proposals": proposals,
        "status_filter": status,
        "counts": counts,
    })


@app.get("/domains/{domain_id}/proposals/{proposal_id}", response_class=HTMLResponse)
async def proposal_detail(
    request: Request,
    domain_id: UUID,
    proposal_id: UUID,
    _user: UserInfo = Depends(verify_auth_web),
    session: AsyncSession = Depends(get_session),
):
    result = await session.execute(
        select(Proposal).where(Proposal.id == proposal_id, Proposal.domain_id == domain_id)
    )
    proposal = result.scalar_one_or_none()
    if not proposal:
        return HTMLResponse("Proposal not found", status_code=404)

    domain_result = await session.execute(select(Domain).where(Domain.id == domain_id))
    domain_obj = domain_result.scalar_one_or_none()

    return templates.TemplateResponse(request, "proposals/detail.html", {
        "domain": {"id": domain_id, "name": domain_obj.name},
        "proposal": proposal,
    })


@app.get("/domains/{domain_id}/sources/{slug}/view", response_class=HTMLResponse)
async def source_content_view(
    request: Request,
    domain_id: UUID,
    slug: str,
    _user: UserInfo = Depends(verify_auth_web),
    session: AsyncSession = Depends(get_session),
):
    """Render a source document's original content."""
    domain_obj = (await session.execute(
        select(Domain).where(Domain.id == domain_id)
    )).scalar_one_or_none()
    if not domain_obj:
        return HTMLResponse("Domain not found", status_code=404)
    source = (await session.execute(
        select(Source).where(Source.domain_id == domain_id, Source.slug == slug)
    )).scalar_one_or_none()
    if not source:
        return HTMLResponse(f"Source not found: {slug}", status_code=404)
    return templates.TemplateResponse(request, "entries/view.html", {
        "domain": {"id": domain_id, "name": domain_obj.name},
        "entry": {"id": slug, "title": source.title or slug, "topic": slug},
        "content_json": json.dumps(source.content),
        "linked_sources": [],
    })


@app.get("/domains/{domain_id}/source/{path:path}", response_class=HTMLResponse)
async def source_view(
    request: Request,
    domain_id: UUID,
    path: str,
    _user: UserInfo = Depends(verify_auth_web),
    session: AsyncSession = Depends(get_session),
):
    """Render a source document by its path (e.g. entries/2026/04/23/scan-ftl-reasons.md).

    Looks up the entry by matching the topic (filename stem) against entries in the domain.
    """
    domain_obj = (await session.execute(
        select(Domain).where(Domain.id == domain_id)
    )).scalar_one_or_none()
    if not domain_obj:
        return HTMLResponse("Domain not found", status_code=404)

    topic = Path(path).stem

    from sqlalchemy.orm import selectinload
    entry = (await session.execute(
        select(Entry).options(selectinload(Entry.sources))
        .where(Entry.domain_id == domain_id, Entry.topic == topic).limit(1)
    )).scalar_one_or_none()
    if not entry:
        return HTMLResponse(f"Source not found: {path}", status_code=404)

    return templates.TemplateResponse(request, "entries/view.html", {
        "domain": {"id": domain_id, "name": domain_obj.name},
        "entry": {"id": entry.id, "title": entry.title, "topic": entry.topic},
        "content_json": json.dumps(entry.content),
        "linked_sources": [{"slug": s.slug, "title": s.title} for s in entry.sources],
    })


@app.get("/domains/{domain_id}/entries/{entry_id}/view", response_class=HTMLResponse)
async def entry_view(
    request: Request,
    domain_id: UUID,
    entry_id: str,
    _user: UserInfo = Depends(verify_auth_web),
    session: AsyncSession = Depends(get_session),
):
    """Render an entry's markdown content in a simple viewer."""
    domain_obj = (await session.execute(
        select(Domain).where(Domain.id == domain_id)
    )).scalar_one_or_none()
    if not domain_obj:
        return HTMLResponse("Domain not found", status_code=404)

    from sqlalchemy.orm import selectinload
    entry = (await session.execute(
        select(Entry).options(selectinload(Entry.sources))
        .where(Entry.domain_id == domain_id, Entry.id == entry_id)
    )).scalar_one_or_none()
    if not entry:
        return HTMLResponse("Entry not found", status_code=404)

    return templates.TemplateResponse(request, "entries/view.html", {
        "domain": {"id": domain_id, "name": domain_obj.name},
        "entry": {"id": entry.id, "title": entry.title, "topic": entry.topic},
        "content_json": json.dumps(entry.content),
        "linked_sources": [{"slug": s.slug, "title": s.title} for s in entry.sources],
    })


@app.get("/domains/{domain_id}/entries/{entry_id}/report", response_class=HTMLResponse)
async def entry_report(
    request: Request,
    domain_id: UUID,
    entry_id: str,
    _user: UserInfo = Depends(verify_auth_web),
    session: AsyncSession = Depends(get_session),
):
    """Render an entry as an interactive report with Explain/What-if buttons on belief references."""
    domain_obj = (await session.execute(
        select(Domain).where(Domain.id == domain_id)
    )).scalar_one_or_none()
    if not domain_obj:
        return HTMLResponse("Domain not found", status_code=404)

    entry = (await session.execute(
        select(Entry).where(Entry.domain_id == domain_id, Entry.id == entry_id)
    )).scalar_one_or_none()
    if not entry:
        return HTMLResponse("Entry not found", status_code=404)

    return templates.TemplateResponse(request, "reports/view.html", {
        "domain": {"id": domain_id, "name": domain_obj.name},
        "entry": {"id": entry.id, "title": entry.title, "topic": entry.topic},
        "content_json": json.dumps(entry.content),
    })


# --- SPA fallback ---

_spa_dist = Path(__file__).parent.parent / "ui" / "dist"
if _spa_dist.exists() and (_spa_dist / "index.html").exists():
    from fastapi.responses import FileResponse

    app.mount("/app/assets", StaticFiles(directory=str(_spa_dist / "assets")), name="spa-assets")

    @app.get("/app/{path:path}")
    @app.get("/app")
    async def spa_fallback(path: str = ""):
        return FileResponse(str(_spa_dist / "index.html"))


def main():
    """Entry point for the reasons-service command."""
    import os
    reload = os.getenv("REASONS_RELOAD", "true").lower() in ("true", "1", "yes")
    uvicorn.run("reasons_service.app:app", host="0.0.0.0", port=8000, reload=reload)


if __name__ == "__main__":
    main()
