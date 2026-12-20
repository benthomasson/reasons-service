"""Authentication: Google OAuth + bearer token with dev-mode bypass."""

import hmac
import logging

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from reasons_service.config import settings
from reasons_service.db.connection import get_session
from reasons_service.db.models import ApiKey, User, Tenant, TenantMember
from reasons_service.rbac import UserInfo, Role

logger = logging.getLogger(__name__)

router = APIRouter()
security = HTTPBearer(auto_error=False)

# Google's public key endpoint for ID token verification
_GOOGLE_TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"
_id_token_cache: dict[str, dict] = {}  # token -> {email, exp}


# --- OAuth routes ---


@router.get("/login")
async def login(request: Request):
    from reasons_service.app import oauth

    if not oauth:
        return HTMLResponse("OAuth not configured. Set GOOGLE_CLIENT_ID and GOOGLE_CLIENT_SECRET.", status_code=501)
    redirect_uri = request.url_for("auth_callback")
    return await oauth.google.authorize_redirect(request, str(redirect_uri))


@router.get("/auth/callback")
async def auth_callback(request: Request, session: AsyncSession = Depends(get_session)):
    from reasons_service.app import oauth

    if not oauth:
        return HTMLResponse("OAuth not configured", status_code=501)

    token = await oauth.google.authorize_access_token(request)
    userinfo = token.get("userinfo", {})
    email = userinfo.get("email", "")

    if not email:
        return HTMLResponse(
            "<html><body style='font-family:sans-serif;display:flex;justify-content:center;"
            "align-items:center;height:100vh;'><div style='text-align:center'>"
            "<h1>Access Denied</h1><p>Could not retrieve email from Google.</p>"
            "</div></body></html>",
            status_code=403,
        )

    email = email.strip().lower()
    result = await session.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()

    if not user:
        user = await _auto_register(email, userinfo.get("name", email), session)
    if not user:
        return HTMLResponse(
            "<html><body style='font-family:sans-serif;display:flex;justify-content:center;"
            "align-items:center;height:100vh;'><div style='text-align:center'>"
            "<h1>Access Denied</h1><p>Your account is not authorized for Reasons Service.</p>"
            "</div></body></html>",
            status_code=403,
        )

    # Clear existing session to prevent session fixation
    request.session.clear()
    request.session["user_email"] = email
    request.session["user_name"] = userinfo.get("name", email)
    return RedirectResponse(url="/domains")


@router.get("/api/auth/me")
async def auth_me(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    session: AsyncSession = Depends(get_session),
):
    """Return the authenticated user's identity and tenant memberships."""
    user = await verify_auth(request, credentials, session)
    tenants: list[dict] = []
    try:
        memberships = await session.execute(
            select(TenantMember.tenant_id, TenantMember.role, Tenant.name, Tenant.display_name)
            .join(Tenant, TenantMember.tenant_id == Tenant.id)
            .where(TenantMember.user_email == user.identity)
        )
        tenants = [
            {
                "tenantId": str(row.tenant_id),
                "tenantName": row.display_name or row.name,
                "role": row.role,
            }
            for row in memberships.all()
        ]
    except Exception:
        logger.debug("Tenant membership query failed (table may not exist)", exc_info=True)
    return {
        "identity": user.identity,
        "role": user.role,
        "display_name": user.display_name,
        "tenants": tenants,
    }


@router.get("/logout")
async def logout(request: Request):
    request.session.clear()
    response = RedirectResponse(url="/login")
    response.delete_cookie("session")
    return response


# --- Google ID token verification ---


async def _verify_google_id_token(token: str) -> str | None:
    """Verify a Google ID token and return the email, or None if invalid.

    Uses Google's tokeninfo endpoint for verification. Results are
    cached briefly to avoid repeated network calls for the same token.
    """
    import time

    # Check cache
    cached = _id_token_cache.get(token)
    if cached and cached.get("exp", 0) > time.time():
        return cached["email"]

    try:
        async with httpx.AsyncClient() as client:
            resp = await client.get(
                _GOOGLE_TOKENINFO_URL,
                params={"id_token": token},
                timeout=10.0,
            )
        if resp.status_code != 200:
            return None
        info = resp.json()

        # Verify the token was issued for our client
        aud = info.get("aud", "")
        if settings.google_client_id and aud != settings.google_client_id:
            logger.warning("ID token audience mismatch: %s != %s", aud, settings.google_client_id)
            return None

        email = info.get("email", "")
        if not email or info.get("email_verified") != "true":
            return None

        # Cache the result
        _id_token_cache[token] = {"email": email, "exp": int(info.get("exp", 0))}

        # Prune expired cache entries
        now = time.time()
        expired = [k for k, v in _id_token_cache.items() if v["exp"] <= now]
        for k in expired:
            del _id_token_cache[k]

        return email
    except Exception:
        logger.exception("Failed to verify Google ID token")
        return None


async def _verify_mcp_access_token(token: str) -> str | None:
    """Check if the token is a valid MCP access token. Returns email or None."""
    import time
    from reasons_service.mcp import _provider

    if not _provider:
        return None

    access = await _provider.load_access_token(token)
    if not access:
        return None
    if access.expires_at and access.expires_at <= time.time():
        return None
    return access.subject


async def _validate_tenant_header(request: Request, session: AsyncSession, user: UserInfo) -> None:
    """Enforce a caller-supplied X-Tenant-ID against the user's memberships.

    MCP forwards the acting user's tenant via X-Tenant-ID. When present it
    must match a tenant the user belongs to (or their default tenant),
    otherwise the request is rejected — the header is a binding assertion,
    not an advisory hint, so a mismatching or foreign tenant cannot be
    smuggled in to widen the caller's scope.
    """
    tenant_id = request.headers.get("X-Tenant-ID")
    if not tenant_id:
        return
    if user.tenant_id == tenant_id:
        return
    try:
        result = await session.execute(
            select(TenantMember.tenant_id).where(
                TenantMember.tenant_id == tenant_id,
                TenantMember.user_email == user.identity,
            )
        )
        if result.first():
            return
    except Exception:
        logger.debug("Tenant membership query failed (table may not exist)", exc_info=True)
    raise HTTPException(
        status_code=403,
        detail="Requested tenant is not accessible for this identity",
    )


def _personal_tenant_slug(email: str) -> str:
    """Injective slug: a@b.c -> personal-a_at_b-c (no collisions)."""
    return "personal-" + email.replace("@", "_at_").replace(".", "-")


async def _auto_register(email: str, display_name: str, session: AsyncSession) -> User | None:
    """Auto-create a reader account with personal tenant if public registration is enabled."""
    if not settings.public_registration:
        return None
    tenant_id = _personal_tenant_slug(email)
    tenant = Tenant(id=tenant_id, name=tenant_id, display_name=email, type="personal")
    session.add(tenant)
    await session.flush()
    user = User(email=email, role=Role.READER, display_name=display_name, tenant_id=tenant_id)
    session.add(user)
    await session.flush()
    from uuid import uuid4
    membership = TenantMember(id=uuid4(), tenant_id=tenant_id, user_email=email, role="tenant_admin")
    session.add(membership)
    await session.commit()
    await session.refresh(user)
    logger.info("Auto-registered public user: %s (tenant: %s)", email, tenant_id)
    return user


def _resolve_visible_tags(db_user: User) -> list[str] | None:
    """Return the user's visible_tags, or None if admin (unrestricted)."""
    if db_user.role == Role.ADMIN:
        return None
    return db_user.visible_tags or []


def _resolve_writable_tags(db_user: User) -> list[str] | None:
    """Return the user's writable_tags, or None if admin (unrestricted)."""
    if db_user.role == Role.ADMIN:
        return None
    return db_user.writable_tags or []


def _user_info(db_user: User) -> UserInfo:
    return UserInfo(
        identity=db_user.email,
        role=db_user.role,
        display_name=db_user.display_name,
        visible_tags=_resolve_visible_tags(db_user),
        writable_tags=_resolve_writable_tags(db_user),
        tenant_id=db_user.tenant_id,
    )


def _resolve_member_visible_tags(member) -> list[str] | None:
    if member.role == Role.ADMIN:
        return None
    return member.visible_tags or []


def _resolve_member_writable_tags(member) -> list[str] | None:
    if member.role == Role.ADMIN:
        return None
    return member.writable_tags or []


async def resolve_domain_role(
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> UserInfo:
    """Resolve the user's effective role for the current domain.

    Runs after verify_auth. Always checks domain membership — if a
    DomainMember record exists, uses the domain-scoped role/tags.
    Falls back to global role for non-members on open domains.
    """
    user: UserInfo = request.state.user
    domain_id = request.path_params.get("domain_id")

    if not domain_id:
        return user

    # Let users check their own membership without being a member
    if request.url.path.endswith("/members/me"):
        return user

    if user.role == Role.ADMIN or user.identity in ("api", "dev", "public"):
        return user

    api_key_domain_ids = getattr(request.state, "api_key_domain_ids", None)
    if api_key_domain_ids is not None:
        if "*" not in api_key_domain_ids and str(domain_id) not in api_key_domain_ids:
            raise HTTPException(status_code=403, detail="API key not authorized for this domain")

    from reasons_service.db.models import Domain, DomainMember
    from uuid import UUID

    result = await session.execute(
        select(Domain.members_only, Domain.public).where(Domain.id == UUID(str(domain_id)))
    )
    row = result.first()
    if not row:
        return user

    member_result = await session.execute(
        select(DomainMember).where(
            DomainMember.domain_id == UUID(str(domain_id)),
            DomainMember.user_email == user.identity,
        )
    )
    member = member_result.scalar_one_or_none()

    if member:
        effective = UserInfo(
            identity=user.identity,
            role=member.role,
            display_name=user.display_name,
            visible_tags=_resolve_member_visible_tags(member),
            writable_tags=_resolve_member_writable_tags(member),
            domain_id=str(domain_id),
        )
        request.state.user = effective
        return effective

    if row.members_only and not row.public:
        raise HTTPException(
            status_code=403,
            detail="You are not a member of this domain",
        )

    return user


# --- Dual auth dependency ---


async def verify_auth(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    session: AsyncSession = Depends(get_session),
) -> UserInfo:
    """Authenticate via bearer token, Google ID token, OAuth session, or dev-mode bypass."""

    # 1. Static API key (programmatic access — legacy, full admin)
    if credentials and settings.api_key and hmac.compare_digest(credentials.credentials, settings.api_key):
        user = UserInfo(identity="api", role=Role.ADMIN)
        request.state.user = user
        return user

    # 2. Database API key (scoped programmatic access)
    if credentials:
        try:
            import hashlib
            from datetime import datetime, timezone
            key_hash = hashlib.sha256(credentials.credentials.encode()).hexdigest()
            result = await session.execute(
                select(ApiKey).where(ApiKey.key_hash == key_hash, ApiKey.revoked == False)  # noqa: E712
            )
            api_key = result.scalar_one_or_none()
            if api_key:
                if api_key.expires_at and api_key.expires_at < datetime.now(timezone.utc):
                    raise HTTPException(status_code=401, detail="API key expired")
                api_key.last_used_at = datetime.now(timezone.utc)
                await session.commit()
                domain_ids = api_key.domain_ids or []
                user = UserInfo(
                    identity=f"apikey:{api_key.name}",
                    role=api_key.role,
                )
                request.state.user = user
                request.state.api_key_scopes = api_key.scopes or []
                request.state.api_key_domain_ids = domain_ids
                return user
        except HTTPException:
            raise
        except Exception:
            logger.debug("API key lookup failed (table may not exist)", exc_info=True)

    # 3. MCP access token (issued by our MCP OAuth provider)
    if credentials:
        email = await _verify_mcp_access_token(credentials.credentials)
        if email:
            email = email.strip().lower()
            result = await session.execute(select(User).where(User.email == email))
            db_user = result.scalar_one_or_none()
            if not db_user:
                db_user = await _auto_register(email, email, session)
            if db_user:
                user = _user_info(db_user)
                await _validate_tenant_header(request, session, user)
                request.state.user = user
                return user
            else:
                raise HTTPException(status_code=403, detail="User not registered")

    # 3. Google ID token (CLI/programmatic access with per-user identity)
    if credentials and settings.google_client_id:
        email = await _verify_google_id_token(credentials.credentials)
        if email:
            email = email.strip().lower()
            result = await session.execute(select(User).where(User.email == email))
            db_user = result.scalar_one_or_none()
            if not db_user:
                db_user = await _auto_register(email, email, session)
            if db_user:
                user = _user_info(db_user)
                await _validate_tenant_header(request, session, user)
                request.state.user = user
                return user
            else:
                raise HTTPException(status_code=403, detail="User not registered")

    # 4. OAuth session (browser access)
    email = request.session.get("user_email")
    if email:
        result = await session.execute(select(User).where(User.email == email))
        db_user = result.scalar_one_or_none()
        if not db_user:
            db_user = await _auto_register(email, request.session.get("user_name", email), session)
        if not db_user:
            raise HTTPException(status_code=403, detail="User not registered")
        user = _user_info(db_user)
        request.state.user = user
        return user

    # 5. Dev mode — no OAuth configured, allow anonymous access
    if not settings.google_client_id:
        user = UserInfo(identity="dev", role=Role.ADMIN, display_name="Developer")
        request.state.user = user
        return user

    raise HTTPException(status_code=401, detail="Not authenticated")


async def verify_auth_or_public(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    session: AsyncSession = Depends(get_session),
) -> UserInfo:
    """Try auth first (preserving real identity); fall back to public access."""
    try:
        return await verify_auth(request, credentials, session)
    except HTTPException as e:
        if e.status_code != 401:
            raise
    # Auth failed with 401 — check if this is a public domain
    domain_id = request.path_params.get("domain_id")
    if domain_id:
        from uuid import UUID
        from reasons_service.db.models import Domain
        result = await session.execute(
            select(Domain.public).where(Domain.id == UUID(str(domain_id)))
        )
        row = result.first()
        if row and row.public:
            user = UserInfo(identity="public", role=Role.READER)
            request.state.user = user
            return user
    raise HTTPException(status_code=401, detail="Not authenticated")


class _LoginRedirect(Exception):
    """Raised to trigger a redirect to /login for unauthenticated web requests."""
    pass


async def verify_auth_web(
    request: Request,
    credentials: HTTPAuthorizationCredentials | None = Depends(security),
    session: AsyncSession = Depends(get_session),
) -> UserInfo:
    """Same as verify_auth but redirects to /login for unauthenticated browser requests."""
    try:
        return await verify_auth(request, credentials, session)
    except HTTPException as e:
        if e.status_code == 401:
            raise _LoginRedirect()
        raise
