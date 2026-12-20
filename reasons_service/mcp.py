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

# --- Shared HTTP client -----------------------------------------------------
#
# Every tool used to construct its own `httpx.AsyncClient` per call, paying
# connection setup and DNS resolution for each request and multiplying
# sockets/fds under burst load. A single pooled client amortizes connection
# cost across all tool calls (see mcp-tools-create-new-httpx-client-per-call).

_client: httpx.AsyncClient | None = None


def _shared_client() -> httpx.AsyncClient:
    """Return the process-wide pooled HTTP client, creating it on first use."""
    global _client
    if _client is None or _client.is_closed:
        _client = httpx.AsyncClient(
            timeout=TIMEOUT,
            limits=httpx.Limits(
                max_connections=20,
                max_keepalive_connections=20,
                keepalive_expiry=30.0,
            ),
        )
    return _client


async def _close_shared_client() -> None:
    """Close the pooled client (used by app shutdown for clean tests)."""
    global _client
    if _client is not None and not _client.is_closed:
        await _client.aclose()
    _client = None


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

        # Decode Google ID token payload (base64url, no signature verification needed
        # since we just got it directly from Google's token endpoint over HTTPS)
        try:
            payload = id_token.split(".")[1]
            payload += "=" * (4 - len(payload) % 4)
            claims = json.loads(base64.urlsafe_b64decode(payload))
        except Exception:
            return HTMLResponse("Failed to decode Google ID token", status_code=502)

        email = claims.get("email", "").strip().lower()
        if not email or not claims.get("email_verified", False):
            return HTMLResponse("Email not verified by Google", status_code=403)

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
    client = _shared_client()
    resp = await client.get(
        f"{BASE_URL}/api/domains/resolve",
        params={"name": domain},
        headers=_headers(),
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
    resp = await _shared_client().get(
        f"{BASE_URL}/api/domains/{pid}/deep-search",
        params={"q": query},
        headers=_headers(),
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
    resp = await _shared_client().get(
        f"{BASE_URL}/api/domains/{pid}/search",
        params={"q": query},
        headers=_headers(),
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
    resp = await _shared_client().get(
        f"{BASE_URL}/api/domains/{pid}/beliefs/{node_id}/full",
        headers=_headers(),
    )
    resp.raise_for_status()
    return json.dumps(resp.json(), indent=2)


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
    resp = await _shared_client().get(
        f"{BASE_URL}/api/domains/{pid}/beliefs/{node_id}/what-if",
        params={"action": action},
        headers=_headers(),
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
    resp = await _shared_client().get(
        f"{BASE_URL}/api/domains/{pid}/beliefs/{node_id}",
        headers=_headers(),
    )
    resp.raise_for_status()
    return json.dumps(resp.json(), indent=2)


@mcp.tool()
async def get_beliefs(node_ids: list[str], domain: str) -> str:
    """Fetch many beliefs in a single call.

    Use this instead of repeated get_belief calls when assembling context
    from a list of belief IDs (e.g. the antecedents of an explanation).

    Args:
        node_ids: Up to 25 belief IDs
        domain: Domain name or UUID
    """
    _require_scope(SCOPE_READ)
    pid = await _resolve(domain)
    resp = await _shared_client().get(
        f"{BASE_URL}/api/domains/{pid}/beliefs/batch",
        params={"node_ids": ",".join(node_ids)},
        headers=_headers(),
    )
    resp.raise_for_status()
    return json.dumps(resp.json(), indent=2)


@mcp.tool()
async def get_neighborhood(node_id: str, domain: str, depth: int = 1) -> str:
    """Get a belief plus its antecedents and dependents in a single call.

    Returns the center belief, the beliefs its justifications rest on
    (antecedents), and the beliefs that depend on it — the local context
    an agent usually needs, without one call per neighbor.

    Args:
        node_id: The belief ID at the center
        domain: Domain name or UUID
        depth: How many hops to expand (1-3, default 1)
    """
    _require_scope(SCOPE_READ)
    pid = await _resolve(domain)
    resp = await _shared_client().get(
        f"{BASE_URL}/api/domains/{pid}/beliefs/{node_id}/neighborhood",
        params={"depth": depth},
        headers=_headers(),
    )
    resp.raise_for_status()
    return json.dumps(resp.json(), indent=2)


@mcp.tool()
async def get_domain_stats(domain: str) -> str:
    """Get aggregate counts for a domain in a single call.

    Returns belief counts by truth value, source/entry/summary counts,
    nogood count, and pending proposal count — without listing anything.

    Args:
        domain: Domain name or UUID
    """
    _require_scope(SCOPE_READ)
    pid = await _resolve(domain)
    resp = await _shared_client().get(
        f"{BASE_URL}/api/domains/{pid}/stats",
        headers=_headers(),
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
    resp = await _shared_client().get(
        f"{BASE_URL}/api/domains/{pid}/issues",
        headers=_headers(),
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
    resp = await _shared_client().get(
        f"{BASE_URL}/api/domains/{pid}/beliefs",
        params=params,
        headers=_headers(),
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
    resp = await _shared_client().get(
        f"{BASE_URL}/api/domains",
        params={"limit": limit, "offset": offset},
        headers=_headers(),
    )
    resp.raise_for_status()
    return json.dumps(resp.json(), indent=2)


@mcp.tool()
async def list_topics(domain: str, limit: int = 50, offset: int = 0) -> str:
    """List the stored topics covered by a domain's knowledge base.

    Returns topic areas with belief counts, giving a quick overview
    of what the domain covers. Use this before searching to understand
    the knowledge base structure. This is a pure read — if no topics have
    been generated yet the list is empty.

    Args:
        domain: Domain name or UUID
        limit: Maximum number of results to return (default 50)
        offset: Number of results to skip (default 0)
    """
    _require_scope(SCOPE_READ)
    pid = await _resolve(domain)
    resp = await _shared_client().get(
        f"{BASE_URL}/api/domains/{pid}/topics",
        params={"limit": limit, "offset": offset},
        headers=_headers(),
    )
    resp.raise_for_status()
    return json.dumps(resp.json(), indent=2)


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
    resp = await _shared_client().get(
        f"{BASE_URL}/api/domains/{pid}/entries",
        params=params,
        headers=_headers(),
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
    resp = await _shared_client().get(
        f"{BASE_URL}/api/domains/{pid}/entries/{entry_id}",
        headers=_headers(),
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
    resp = await _shared_client().get(
        f"{BASE_URL}/api/domains/{pid}/sources",
        params={"limit": limit, "offset": offset},
        headers=_headers(),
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
    resp = await _shared_client().get(
        f"{BASE_URL}/api/domains/{pid}/sources/{slug}",
        headers=_headers(),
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
    resp = await _shared_client().get(
        f"{BASE_URL}/api/domains/{pid}/summaries",
        params=params,
        headers=_headers(),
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
    resp = await _shared_client().post(
        f"{BASE_URL}/api/domains/{pid}/beliefs/propose",
        json={
            "proposal_type": "add",
            "proposed_text": text,
            "rationale": rationale or None,
        },
        headers=_headers(),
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
    resp = await _shared_client().post(
        f"{BASE_URL}/api/domains/{pid}/beliefs/propose",
        json={
            "proposal_type": "retract",
            "target_node_id": node_id,
            "rationale": rationale or None,
        },
        headers=_headers(),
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
    resp = await _shared_client().get(
        f"{BASE_URL}/api/domains/{pid}/beliefs/proposed",
        params=params,
        headers=_headers(),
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
    resp = await _shared_client().get(
        f"{BASE_URL}/api/domains/{pid}/beliefs/proposed/{proposal_id}",
        headers=_headers(),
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
    resp = await _shared_client().put(
        f"{BASE_URL}/api/domains/{pid}/beliefs/proposed/{proposal_id}",
        json={"status": "approved"},
        headers=_headers(),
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
    resp = await _shared_client().put(
        f"{BASE_URL}/api/domains/{pid}/beliefs/proposed/{proposal_id}",
        json={"status": "rejected", "review_notes": reason or None},
        headers=_headers(),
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
    resp = await _shared_client().delete(
        f"{BASE_URL}/api/domains/{pid}/beliefs/proposed/{proposal_id}",
        headers=_headers(),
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
    resp = await _shared_client().get(
        f"{BASE_URL}/api/domains/{pid}/summaries/{summary_id}",
        headers=_headers(),
    )
    resp.raise_for_status()
    return json.dumps(resp.json(), indent=2)
