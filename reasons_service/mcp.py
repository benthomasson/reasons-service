"""MCP server mounted at /mcp — exposes reasons-service tools over streamable HTTP."""

import base64
import json
import secrets
import time

import httpx
from mcp.server.fastmcp import FastMCP
from mcp.shared.exceptions import McpError
from mcp.types import INVALID_PARAMS
from starlette.requests import Request
from starlette.responses import HTMLResponse, RedirectResponse, Response

from reasons_service.config import settings

SCOPE_READ = "reasons:read"
SCOPE_PROPOSE = "reasons:propose"
SCOPE_REVIEW = "reasons:review"
VALID_SCOPES = frozenset({SCOPE_READ, SCOPE_PROPOSE, SCOPE_REVIEW})

BASE_URL = settings.mcp_base_url
TIMEOUT = 120.0

# --- Auth configuration (conditional on Google OAuth being set up) ---

_auth_kwargs: dict = {}
_provider = None

if settings.google_client_id and settings.google_client_secret:
    from mcp.server.auth.settings import AuthSettings, ClientRegistrationOptions

    from reasons_service.mcp_auth import ReasonsOAuthProvider

    _provider = ReasonsOAuthProvider(
        google_client_id=settings.google_client_id,
        google_client_secret=settings.google_client_secret,
        callback_url=f"{settings.mcp_issuer_url}/oauth/callback",
    )
    _auth_kwargs = {
        "auth_server_provider": _provider,
        "auth": AuthSettings(
            issuer_url=settings.mcp_issuer_url,
            resource_server_url=settings.mcp_issuer_url,
            client_registration_options=ClientRegistrationOptions(enabled=True),
        ),
    }


# --- Google ID token verification (signature-checked) ---

# Google's public JWKS endpoint — the keys used to sign Google-issued ID tokens.
_GOOGLE_JWKS_URL = "https://www.googleapis.com/oauth2/v3/certs"
# Google ID tokens may use either form as the issuer claim.
_GOOGLE_ISSUERS = ("accounts.google.com", "https://accounts.google.com")
_JWKS_CACHE_MAX_AGE = 3600.0  # seconds a fetched key set is considered fresh


class _JwksCache:
    """Tiny cache for Google's public signing keys.

    Keeps the last fetched key set along with the time it was fetched so the
    Google endpoint is not hit for every login, while still allowing a forced
    refresh when a token carries an unknown `kid` (Google rotates keys).
    """

    def __init__(self) -> None:
        self.key_set = None
        self.kids: frozenset[str] = frozenset()
        self.fetched_at = 0.0

    def is_fresh(self, now: float) -> bool:
        return self.key_set is not None and (now - self.fetched_at) < _JWKS_CACHE_MAX_AGE


_jwks_cache = _JwksCache()


def _load_authlib_jose():
    """Import authlib's JOSE verifier, silencing its import-time deprecation notice."""
    import warnings

    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)
        from authlib.jose import JoseError, JsonWebKey, jwt

    return JoseError, JsonWebKey, jwt


async def _fetch_google_jwks(force_refresh: bool = False):
    """Fetch (and cache) Google's public JWKS as an authlib KeySet."""
    now = time.time()
    if not force_refresh and _jwks_cache.is_fresh(now):
        return _jwks_cache.key_set

    _, JsonWebKey, _ = _load_authlib_jose()

    async with httpx.AsyncClient() as client:
        resp = await client.get(_GOOGLE_JWKS_URL, timeout=10.0)
        resp.raise_for_status()
        raw = resp.json()

    _jwks_cache.key_set = JsonWebKey.import_key_set(raw)
    _jwks_cache.kids = frozenset(
        k.get("kid") for k in raw.get("keys", []) if k.get("kid")
    )
    _jwks_cache.fetched_at = now
    return _jwks_cache.key_set


def _token_kid(token: str) -> str | None:
    """Read the `kid` from a JWT header without verifying anything.

    Used only to decide whether a JWKS refresh is needed before verification.
    """
    try:
        header_segment = token.split(".")[0]
        header_segment += "=" * (4 - len(header_segment) % 4)
        header = json.loads(base64.urlsafe_b64decode(header_segment))
        kid = header.get("kid")
        return str(kid) if kid else None
    except Exception:
        return None


async def verify_google_id_token(id_token: str) -> dict:
    """Cryptographically verify a Google ID token and return its claims.

    Unlike decoding the payload directly, this checks the RS256 signature
    against Google's published JWKS and validates the issuer, audience and
    expiry before the claims are trusted. Raises ValueError when the token
    cannot be trusted.
    """
    if not id_token:
        raise ValueError("Missing Google ID token")

    JoseError, _, jwt = _load_authlib_jose()

    claims_options = {
        "iss": {"essential": True, "values": list(_GOOGLE_ISSUERS)},
        "aud": {"essential": True, "value": settings.google_client_id},
        "exp": {"essential": True},
    }

    def _decode(key_set):
        # jwt.decode verifies the JWS signature (raising BadSignatureError on
        # any tampering) before the payload is returned.
        claims = jwt.decode(id_token, key_set, claims_options=claims_options)
        claims.validate()
        return dict(claims)

    kid = _token_kid(id_token)
    known_kid = kid is not None and kid in _jwks_cache.kids

    # Google rotates signing keys; refresh when the token's kid is unknown to us.
    force_refresh = kid is not None and not known_kid
    try:
        return _decode(await _fetch_google_jwks(force_refresh=force_refresh))
    except JoseError as exc:
        raise ValueError(f"Google ID token failed verification: {exc}") from exc
    except ValueError:
        if known_kid:
            # The key was present but the signature still failed: no point refetching.
            raise
        # Either Google rotated keys or the kid is simply not Google's.
        # One forced refetch (bounded by the unknown-kid case), then give up.
        try:
            return _decode(await _fetch_google_jwks(force_refresh=True))
        except JoseError as retry_exc:
            raise ValueError(
                f"Google ID token failed verification: {retry_exc}"
            ) from retry_exc


def _denied_response(message: str, status_code: int = 403) -> HTMLResponse:
    return HTMLResponse(
        "<html><body style='font-family:sans-serif;display:flex;justify-content:center;"
        "align-items:center;height:100vh;'><div style='text-align:center'>"
        f"<h1>Access Denied</h1><p>{message}</p>"
        "</div></body></html>",
        status_code=status_code,
    )

mcp = FastMCP(
    "reasons-service",
    stateless_http=True,
    json_response=True,
    streamable_http_path="/",
    transport_security={"enable_dns_rebinding_protection": False},
    **_auth_kwargs,
)


# --- Google OAuth callback (only when auth is enabled) ---

if _provider:

    @mcp.custom_route("/oauth/callback", methods=["GET"])
    async def google_oauth_callback(request: Request) -> Response:
        code = request.query_params.get("code")
        state = request.query_params.get("state")
        error = request.query_params.get("error")

        if error:
            return HTMLResponse(f"Google OAuth error: {error}", status_code=400)
        if not code or not state:
            return HTMLResponse("Missing code or state parameter", status_code=400)

        pending = _provider._pending_auth.pop(state, None)
        if not pending:
            return HTMLResponse("Invalid or expired state", status_code=400)

        mcp_params = pending["params"]
        mcp_client_id = pending["client_id"]

        # Exchange Google auth code for tokens
        async with httpx.AsyncClient() as client:
            resp = await client.post(
                "https://oauth2.googleapis.com/token",
                data={
                    "code": code,
                    "client_id": settings.google_client_id,
                    "client_secret": settings.google_client_secret,
                    "redirect_uri": f"{settings.mcp_issuer_url}/oauth/callback",
                    "grant_type": "authorization_code",
                },
                timeout=10.0,
            )

        if resp.status_code != 200:
            return HTMLResponse(f"Google token exchange failed: {resp.text}", status_code=502)

        google_tokens = resp.json()
        id_token = google_tokens.get("id_token", "")

        # Verify the Google ID token signature against Google's published
        # signing keys. Only claims from a signature-verified token are
        # trusted — the email_verified gate below is meaningless otherwise.
        try:
            claims = await verify_google_id_token(id_token)
        except ValueError as exc:
            return HTMLResponse(str(exc), status_code=403)

        email = str(claims.get("email", "")).strip().lower()
        if not email or not claims.get("email_verified", False):
            return _denied_response("Email not verified by Google")

        # Verify user exists in database (auto-register as reader if enabled)
        from sqlalchemy import select

        from reasons_service.db.connection import async_session
        from reasons_service.db.models import User
        from reasons_service.auth import _auto_register

        async with async_session() as session:
            result = await session.execute(select(User).where(User.email == email))
            user = result.scalar_one_or_none()
            if not user:
                user = await _auto_register(email, email, session)

        if not user:
            return HTMLResponse(
                "<html><body style='font-family:sans-serif;display:flex;justify-content:center;"
                "align-items:center;height:100vh;'><div style='text-align:center'>"
                "<h1>Access Denied</h1><p>Your account is not authorized for Reasons Service.</p>"
                "</div></body></html>",
                status_code=403,
            )

        # Issue MCP authorization code
        from mcp.server.auth.provider import AuthorizationCode, construct_redirect_uri

        mcp_code = secrets.token_urlsafe(32)
        _provider._auth_codes[mcp_code] = AuthorizationCode(
            code=mcp_code,
            scopes=mcp_params.scopes or [],
            expires_at=time.time() + 600,
            client_id=mcp_client_id,
            code_challenge=mcp_params.code_challenge,
            redirect_uri=mcp_params.redirect_uri,
            redirect_uri_provided_explicitly=mcp_params.redirect_uri_provided_explicitly,
            resource=mcp_params.resource,
            subject=email,
        )

        redirect_url = construct_redirect_uri(
            str(mcp_params.redirect_uri),
            code=mcp_code,
            state=mcp_params.state,
        )
        return RedirectResponse(url=redirect_url, status_code=302)


# --- Helpers ---


def _headers() -> dict[str, str]:
    from mcp.server.auth.middleware.auth_context import get_access_token

    access_token = get_access_token()
    if access_token:
        return {"Authorization": f"Bearer {access_token.token}"}
    if settings.api_key:
        return {"Authorization": f"Bearer {settings.api_key}"}
    return {}


def _require_scope(*scopes: str) -> None:
    """Check that the MCP access token has at least one of the required scopes."""
    from mcp.server.auth.middleware.auth_context import get_access_token

    access_token = get_access_token()
    if not access_token:
        return
    if not access_token.scopes:
        return
    if not any(s in access_token.scopes for s in scopes):
        raise McpError(INVALID_PARAMS, f"Missing required scope: {' or '.join(scopes)}")


async def _resolve(domain: str) -> str:
    if len(domain) == 36 and domain.count("-") == 4:
        return domain
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{BASE_URL}/api/domains/resolve",
            params={"name": domain},
            headers=_headers(),
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        return resp.json()["id"]


# --- Tier 1: Core knowledge access ---


@mcp.tool()
async def deep_search(query: str, domain: str) -> str:
    """Search beliefs and source documents with IDF-ranked results. No LLM call, sub-second response.

    This is the recommended search tool. It runs dual-path retrieval across
    the belief network and source document chunks, returning pre-ranked
    context ready for synthesis.

    Args:
        query: The question or search terms
        domain: Domain name or UUID
    """
    _require_scope(SCOPE_READ)
    pid = await _resolve(domain)
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{BASE_URL}/api/domains/{pid}/deep-search",
            params={"q": query},
            headers=_headers(),
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        return json.dumps(resp.json(), indent=2)



@mcp.tool()
async def search(query: str, domain: str) -> str:
    """Full-text search across beliefs, entries, and source documents.

    Returns matching beliefs (with IN/OUT truth values), entry titles,
    and source chunk snippets.

    Args:
        query: Search terms
        domain: Domain name or UUID
    """
    _require_scope(SCOPE_READ)
    pid = await _resolve(domain)
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{BASE_URL}/api/domains/{pid}/search",
            params={"q": query},
            headers=_headers(),
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        return json.dumps(resp.json(), indent=2)


# --- Tier 2: Belief exploration ---


@mcp.tool()
async def explain_belief(node_id: str, domain: str) -> str:
    """Explain why a belief is IN or OUT by tracing its justification chain.

    Args:
        node_id: The belief ID to explain
        domain: Domain name or UUID
    """
    _require_scope(SCOPE_READ)
    pid = await _resolve(domain)
    async with httpx.AsyncClient() as client:
        belief = await client.get(
            f"{BASE_URL}/api/domains/{pid}/beliefs/{node_id}",
            headers=_headers(),
            timeout=TIMEOUT,
        )
        belief.raise_for_status()
        explanation = await client.get(
            f"{BASE_URL}/api/domains/{pid}/beliefs/{node_id}/explain",
            headers=_headers(),
            timeout=TIMEOUT,
        )
        explanation.raise_for_status()
        return json.dumps({"belief": belief.json(), "explanation": explanation.json()}, indent=2)


@mcp.tool()
async def what_if(node_id: str, action: str = "retract", domain: str = "") -> str:
    """Simulate retracting or asserting a belief without modifying the database.

    Shows the cascade: which beliefs would go OUT (retract) or come back IN (assert).

    Args:
        node_id: The belief ID to simulate
        action: "retract" or "assert"
        domain: Domain name or UUID
    """
    _require_scope(SCOPE_READ)
    pid = await _resolve(domain)
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{BASE_URL}/api/domains/{pid}/beliefs/{node_id}/what-if",
            params={"action": action},
            headers=_headers(),
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        return json.dumps(resp.json(), indent=2)


@mcp.tool()
async def get_belief(node_id: str, domain: str) -> str:
    """Get full details for a specific belief including justifications and dependents.

    Args:
        node_id: The belief ID
        domain: Domain name or UUID
    """
    _require_scope(SCOPE_READ)
    pid = await _resolve(domain)
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{BASE_URL}/api/domains/{pid}/beliefs/{node_id}",
            headers=_headers(),
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        return json.dumps(resp.json(), indent=2)


@mcp.tool()
async def find_issues(domain: str) -> str:
    """Find gated beliefs — beliefs that are OUT because an IN blocker appears in their unless-list.

    Each blocker is an IN belief that gates one or more conclusions via an
    unless relationship. The gated beliefs would come back IN if the blocker
    were retracted. Useful for identifying active obstacles in the knowledge base.

    Args:
        domain: Domain name or UUID
    """
    _require_scope(SCOPE_READ)
    pid = await _resolve(domain)
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{BASE_URL}/api/domains/{pid}/issues",
            headers=_headers(),
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
        return json.dumps({"gated": data.get("gated", [])}, indent=2)


@mcp.tool()
async def list_beliefs(status: str = "", domain: str = "", limit: int = 50, offset: int = 0) -> str:
    """List beliefs in the knowledge base with pagination.

    Args:
        status: Filter by truth value -- "IN", "OUT", or empty for all
        domain: Domain name or UUID
        limit: Maximum number of results to return (default 50)
        offset: Number of results to skip (default 0)
    """
    _require_scope(SCOPE_READ)
    pid = await _resolve(domain)
    params: dict = {"limit": limit, "offset": offset}
    if status:
        params["status"] = status
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{BASE_URL}/api/domains/{pid}/beliefs",
            params=params,
            headers=_headers(),
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        return json.dumps(resp.json(), indent=2)


# --- Tier 3: Content browsing ---


@mcp.tool()
async def list_domains(limit: int = 50, offset: int = 0) -> str:
    """List all available knowledge bases with belief, entry, and source counts.

    Args:
        limit: Maximum number of results to return (default 50)
        offset: Number of results to skip (default 0)
    """
    _require_scope(SCOPE_READ)
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{BASE_URL}/api/domains",
            params={"limit": limit, "offset": offset},
            headers=_headers(),
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        return json.dumps(resp.json(), indent=2)


@mcp.tool()
async def list_topics(domain: str, limit: int = 50, offset: int = 0) -> str:
    """List the main topics covered by a domain's knowledge base.

    Returns topic areas with belief counts, giving a quick overview
    of what the domain covers. Use this before searching to understand
    the knowledge base structure.

    Args:
        domain: Domain name or UUID
        limit: Maximum number of results to return (default 50)
        offset: Number of results to skip (default 0)
    """
    _require_scope(SCOPE_READ)
    pid = await _resolve(domain)
    params: dict = {"limit": limit, "offset": offset}
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{BASE_URL}/api/domains/{pid}/topics",
            params=params,
            headers=_headers(),
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        data = resp.json()
        if not data.get("items"):
            gen = await client.post(
                f"{BASE_URL}/api/domains/{pid}/topics/generate",
                headers=_headers(),
                timeout=TIMEOUT,
            )
            gen.raise_for_status()
            resp = await client.get(
                f"{BASE_URL}/api/domains/{pid}/topics",
                params=params,
                headers=_headers(),
                timeout=TIMEOUT,
            )
            resp.raise_for_status()
            data = resp.json()
        return json.dumps(data, indent=2)


@mcp.tool()
async def list_entries(topic: str = "", domain: str = "", limit: int = 50, offset: int = 0) -> str:
    """List analysis entries (reports, findings, assessments).

    Args:
        topic: Filter by topic slug, or empty for all entries
        domain: Domain name or UUID
        limit: Maximum number of results to return (default 50)
        offset: Number of results to skip (default 0)
    """
    _require_scope(SCOPE_READ)
    pid = await _resolve(domain)
    params: dict = {"limit": limit, "offset": offset}
    if topic:
        params["topic"] = topic
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{BASE_URL}/api/domains/{pid}/entries",
            params=params,
            headers=_headers(),
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        return json.dumps(resp.json(), indent=2)


@mcp.tool()
async def get_entry(entry_id: str, domain: str) -> str:
    """Read the full content of an analysis entry.

    Args:
        entry_id: The entry ID
        domain: Domain name or UUID
    """
    _require_scope(SCOPE_READ)
    pid = await _resolve(domain)
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{BASE_URL}/api/domains/{pid}/entries/{entry_id}",
            headers=_headers(),
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        return json.dumps(resp.json(), indent=2)


@mcp.tool()
async def list_sources(domain: str, limit: int = 50, offset: int = 0) -> str:
    """List source documents in a domain with metadata (title, author, content_type).

    Args:
        domain: Domain name or UUID
        limit: Maximum number of results to return (default 50)
        offset: Number of results to skip (default 0)
    """
    _require_scope(SCOPE_READ)
    pid = await _resolve(domain)
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{BASE_URL}/api/domains/{pid}/sources",
            params={"limit": limit, "offset": offset},
            headers=_headers(),
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        return json.dumps(resp.json(), indent=2)


@mcp.tool()
async def get_source(slug: str, domain: str) -> str:
    """Read a source document's metadata (title, author, description, content_type, license).

    Args:
        slug: The source slug
        domain: Domain name or UUID
    """
    _require_scope(SCOPE_READ)
    pid = await _resolve(domain)
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{BASE_URL}/api/domains/{pid}/sources/{slug}",
            headers=_headers(),
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        return json.dumps(resp.json(), indent=2)


@mcp.tool()
async def list_summaries(topic: str = "", domain: str = "", limit: int = 50, offset: int = 0) -> str:
    """List summaries in a domain.

    Args:
        topic: Filter by topic slug, or empty for all summaries
        domain: Domain name or UUID
        limit: Maximum number of results to return (default 50)
        offset: Number of results to skip (default 0)
    """
    _require_scope(SCOPE_READ)
    pid = await _resolve(domain)
    params: dict = {"limit": limit, "offset": offset}
    if topic:
        params["topic"] = topic
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{BASE_URL}/api/domains/{pid}/summaries",
            params=params,
            headers=_headers(),
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        return json.dumps(resp.json(), indent=2)


# --- Tier 4: Proposals ---


@mcp.tool()
async def propose_belief(text: str, domain: str, rationale: str = "") -> str:
    """Propose adding a new belief to the knowledge base.

    The proposal is staged for review — it does not modify beliefs directly.

    Args:
        text: The belief text to propose
        domain: Domain name or UUID
        rationale: Why this belief should be added
    """
    _require_scope(SCOPE_PROPOSE)
    pid = await _resolve(domain)
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            f"{BASE_URL}/api/domains/{pid}/beliefs/propose",
            json={
                "proposal_type": "add",
                "proposed_text": text,
                "rationale": rationale or None,
            },
            headers=_headers(),
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        return json.dumps(resp.json(), indent=2)


@mcp.tool()
async def propose_retraction(node_id: str, domain: str, rationale: str = "") -> str:
    """Propose retracting an existing belief.

    The proposal is staged for review — it does not modify beliefs directly.

    Args:
        node_id: The belief ID to propose retracting
        domain: Domain name or UUID
        rationale: Why this belief should be retracted
    """
    _require_scope(SCOPE_PROPOSE)
    pid = await _resolve(domain)
    async with httpx.AsyncClient() as client:
        resp = await client.post(
            f"{BASE_URL}/api/domains/{pid}/beliefs/propose",
            json={
                "proposal_type": "retract",
                "target_node_id": node_id,
                "rationale": rationale or None,
            },
            headers=_headers(),
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        return json.dumps(resp.json(), indent=2)


@mcp.tool()
async def list_proposals(domain: str, status: str = "pending", limit: int = 50, offset: int = 0) -> str:
    """List belief change proposals.

    Args:
        domain: Domain name or UUID
        status: Filter by status — "pending", "approved", "rejected", "withdrawn", "stale", or empty for all
        limit: Maximum number of results to return (default 50)
        offset: Number of results to skip (default 0)
    """
    _require_scope(SCOPE_PROPOSE, SCOPE_REVIEW)
    pid = await _resolve(domain)
    params: dict = {"limit": limit, "offset": offset}
    if status:
        params["status"] = status
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{BASE_URL}/api/domains/{pid}/beliefs/proposed",
            params=params,
            headers=_headers(),
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        return json.dumps(resp.json(), indent=2)


@mcp.tool()
async def get_proposal(proposal_id: str, domain: str) -> str:
    """Get full details of a specific proposal.

    Args:
        proposal_id: The proposal UUID
        domain: Domain name or UUID
    """
    _require_scope(SCOPE_PROPOSE, SCOPE_REVIEW)
    pid = await _resolve(domain)
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{BASE_URL}/api/domains/{pid}/beliefs/proposed/{proposal_id}",
            headers=_headers(),
            timeout=TIMEOUT,
        )
        if resp.status_code == 404:
            return json.dumps({"error": "Proposal not found", "id": proposal_id})
        resp.raise_for_status()
        return json.dumps(resp.json(), indent=2)


@mcp.tool()
async def accept_proposal(proposal_id: str, domain: str) -> str:
    """Accept a pending proposal and apply the mutation. Requires reviewer or admin role.

    The proposed change (add/retract/modify/nogood) is applied to the belief
    network after drift re-validation. If the target has drifted since the
    proposal was created, it is marked stale instead of applied.

    Args:
        proposal_id: The proposal UUID to accept
        domain: Domain name or UUID
    """
    _require_scope(SCOPE_REVIEW)
    pid = await _resolve(domain)
    async with httpx.AsyncClient() as client:
        resp = await client.put(
            f"{BASE_URL}/api/domains/{pid}/beliefs/proposed/{proposal_id}",
            json={"status": "approved"},
            headers=_headers(),
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        return json.dumps(resp.json(), indent=2)


@mcp.tool()
async def reject_proposal(proposal_id: str, domain: str, reason: str = "") -> str:
    """Reject a pending proposal. Requires reviewer or admin role.

    Args:
        proposal_id: The proposal UUID to reject
        domain: Domain name or UUID
        reason: Why the proposal is being rejected
    """
    _require_scope(SCOPE_REVIEW)
    pid = await _resolve(domain)
    async with httpx.AsyncClient() as client:
        resp = await client.put(
            f"{BASE_URL}/api/domains/{pid}/beliefs/proposed/{proposal_id}",
            json={"status": "rejected", "review_notes": reason or None},
            headers=_headers(),
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        return json.dumps(resp.json(), indent=2)


@mcp.tool()
async def withdraw_proposal(proposal_id: str, domain: str) -> str:
    """Withdraw a pending proposal you created. Only the original proposer can withdraw.

    Args:
        proposal_id: The proposal UUID to withdraw
        domain: Domain name or UUID
    """
    _require_scope(SCOPE_PROPOSE)
    pid = await _resolve(domain)
    async with httpx.AsyncClient() as client:
        resp = await client.delete(
            f"{BASE_URL}/api/domains/{pid}/beliefs/proposed/{proposal_id}",
            headers=_headers(),
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        return json.dumps(resp.json(), indent=2)


@mcp.tool()
async def get_summary(summary_id: str, domain: str) -> str:
    """Read the full content of a summary.

    Args:
        summary_id: The summary ID
        domain: Domain name or UUID
    """
    _require_scope(SCOPE_READ)
    pid = await _resolve(domain)
    async with httpx.AsyncClient() as client:
        resp = await client.get(
            f"{BASE_URL}/api/domains/{pid}/summaries/{summary_id}",
            headers=_headers(),
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        return json.dumps(resp.json(), indent=2)
