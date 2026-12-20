"""Data access API routes — sources, entries, claims, search."""

import asyncio
from uuid import UUID

from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from reasons_service.audit import audit_log, fire_audit
from reasons_service.auth import verify_auth, verify_auth_or_public
from reasons_service.rbac import Action, Role, UserInfo, require_action
from pydantic import BaseModel
from sqlalchemy import func, insert, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from reasons_service.chunking import chunk_markdown
from reasons_service.config import settings
from reasons_service.db.connection import get_session, get_sync_session
from reasons_service.db.models import Domain, Entry, Proposal, Source, SourceChunk, Summary, Topic, User, entry_sources, summary_sources
from reasons_service.db.search import fts_clause
from reasons_service.rms import api as rms_api

router = APIRouter(prefix="/api/domains/{domain_id}", tags=["data"])

MAX_PAGE_LIMIT = 1000
MAX_BATCH_NODES = 25
MAX_NEIGHBORHOOD_DEPTH = 3


def _clamp_pagination(limit: int, offset: int) -> tuple[int, int]:
    return max(1, min(limit, MAX_PAGE_LIMIT)), max(0, offset)


@router.get("/sources")
async def list_sources(
    domain_id: UUID,
    limit: int = 50,
    offset: int = 0,
    session: AsyncSession = Depends(get_session),
):
    limit, offset = _clamp_pagination(limit, offset)
    base = select(Source).where(Source.domain_id == domain_id)
    total_result = await session.execute(select(func.count()).select_from(base.subquery()))
    total = total_result.scalar() or 0
    result = await session.execute(
        select(Source.id, Source.slug, Source.url, Source.word_count, Source.fetched_at,
               Source.title, Source.author, Source.content_type)
        .where(Source.domain_id == domain_id)
        .order_by(Source.fetched_at.desc())
        .limit(limit)
        .offset(offset)
    )
    return {
        "items": [dict(r._mapping) for r in result.all()],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/sources/{slug}")
async def get_source(domain_id: UUID, slug: str, session: AsyncSession = Depends(get_session)):
    result = await session.execute(
        select(Source).where(Source.domain_id == domain_id, Source.slug == slug)
    )
    source = result.scalar_one_or_none()
    if not source:
        return {"error": "Source not found"}
    # Count linked entries
    entry_count_result = await session.execute(
        select(func.count()).select_from(entry_sources).where(
            entry_sources.c.source_id == source.id
        )
    )
    return {
        "slug": source.slug,
        "url": source.url,
        "word_count": source.word_count,
        "entry_count": entry_count_result.scalar(),
        "fetched_at": source.fetched_at.isoformat() if source.fetched_at else None,
        "title": source.title,
        "description": source.description,
        "author": source.author,
        "content_type": source.content_type,
        "added_by": source.added_by,
        "license": source.license,
        "content": source.content,
    }


@router.get("/sources/{slug}/entries")
async def list_source_entries(
    domain_id: UUID,
    slug: str,
    limit: int = 50,
    offset: int = 0,
    session: AsyncSession = Depends(get_session),
):
    """List all entries linked to a source."""
    limit, offset = _clamp_pagination(limit, offset)
    source = await session.execute(
        select(Source.id).where(Source.domain_id == domain_id, Source.slug == slug)
    )
    source_id = source.scalar_one_or_none()
    if source_id is None:
        return {"error": "Source not found"}
    base = (
        select(Entry.id, Entry.topic, Entry.title, Entry.created_at)
        .join(entry_sources, (entry_sources.c.entry_id == Entry.id) & (entry_sources.c.entry_domain_id == Entry.domain_id))
        .where(entry_sources.c.source_id == source_id)
    )
    total_result = await session.execute(select(func.count()).select_from(base.subquery()))
    total = total_result.scalar() or 0
    result = await session.execute(base.order_by(Entry.created_at.desc()).limit(limit).offset(offset))
    return {
        "items": [dict(r._mapping) for r in result.all()],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/entries")
async def list_entries(
    domain_id: UUID,
    topic: str | None = None,
    limit: int = 50,
    offset: int = 0,
    session: AsyncSession = Depends(get_session),
):
    limit, offset = _clamp_pagination(limit, offset)
    base = select(Entry).where(Entry.domain_id == domain_id)
    if topic:
        base = base.where(Entry.topic == topic)
    total_result = await session.execute(select(func.count()).select_from(base.subquery()))
    total = total_result.scalar() or 0
    q = base.options(selectinload(Entry.sources)).order_by(Entry.created_at.desc()).limit(limit).offset(offset)
    result = await session.execute(q)
    entries = result.scalars().all()
    return {
        "items": [
            {
                "id": e.id,
                "topic": e.topic,
                "title": e.title,
                "created_at": e.created_at.isoformat() if e.created_at else None,
                "source_slugs": [s.slug for s in e.sources],
            }
            for e in entries
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/entries/{entry_id}")
async def get_entry(domain_id: UUID, entry_id: str, session: AsyncSession = Depends(get_session)):
    result = await session.execute(
        select(Entry)
        .options(selectinload(Entry.sources))
        .where(Entry.domain_id == domain_id, Entry.id == entry_id)
    )
    entry = result.scalar_one_or_none()
    if not entry:
        return {"error": "Entry not found"}
    return {
        "id": entry.id,
        "topic": entry.topic,
        "title": entry.title,
        "content": entry.content,
        "created_at": entry.created_at.isoformat(),
        "sources": [
            {"slug": s.slug, "url": s.url, "word_count": s.word_count, "title": s.title}
            for s in entry.sources
        ],
    }


@router.get("/summaries")
async def list_summaries(
    domain_id: UUID,
    topic: str | None = None,
    limit: int = 50,
    offset: int = 0,
    session: AsyncSession = Depends(get_session),
):
    limit, offset = _clamp_pagination(limit, offset)
    base = select(Summary).where(Summary.domain_id == domain_id)
    if topic:
        base = base.where(Summary.topic == topic)
    total_result = await session.execute(select(func.count()).select_from(base.subquery()))
    total = total_result.scalar() or 0
    q = base.options(selectinload(Summary.sources)).order_by(Summary.created_at.desc()).limit(limit).offset(offset)
    result = await session.execute(q)
    summaries = result.scalars().all()
    return {
        "items": [
            {
                "id": s.id,
                "topic": s.topic,
                "title": s.title,
                "created_at": s.created_at.isoformat() if s.created_at else None,
                "source_slugs": [src.slug for src in s.sources],
            }
            for s in summaries
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get("/summaries/{summary_id}")
async def get_summary(domain_id: UUID, summary_id: str, session: AsyncSession = Depends(get_session)):
    result = await session.execute(
        select(Summary)
        .options(selectinload(Summary.sources))
        .where(Summary.domain_id == domain_id, Summary.id == summary_id)
    )
    summary = result.scalar_one_or_none()
    if not summary:
        return {"error": "Summary not found"}
    return {
        "id": summary.id,
        "topic": summary.topic,
        "title": summary.title,
        "content": summary.content,
        "created_at": summary.created_at.isoformat(),
        "sources": [
            {"slug": s.slug, "url": s.url, "word_count": s.word_count, "title": s.title}
            for s in summary.sources
        ],
    }


@router.get("/beliefs")
async def list_beliefs(
    domain_id: UUID,
    status: str | None = None,
    limit: int = 50,
    offset: int = 0,
    user: UserInfo = Depends(verify_auth_or_public),
):
    limit, offset = _clamp_pagination(limit, offset)
    result = await asyncio.to_thread(
        rms_api.list_nodes, domain_id, status=status, visible_to=user.visible_tags,
        limit=limit, offset=offset,
    )
    return {
        "items": result.get("nodes", []),
        "total": result.get("count", 0),
        "limit": limit,
        "offset": offset,
    }


@router.get("/beliefs/status")
async def beliefs_status(domain_id: UUID, user: UserInfo = Depends(verify_auth_or_public)):
    result = await asyncio.to_thread(rms_api.get_status, domain_id, visible_to=user.visible_tags)
    return result


@router.get("/stats")
async def domain_stats(
    domain_id: UUID,
    session: AsyncSession = Depends(get_session),
    user: UserInfo = Depends(verify_auth_or_public),
):
    """Aggregate domain counts in a single round trip.

    Replaces the agent pattern of issuing several list calls just to learn
    how large a knowledge base is (each of which costs an auth lookup and
    an unbounded read).
    """
    source_count = await session.scalar(
        select(func.count()).select_from(Source).where(Source.domain_id == domain_id)
    ) or 0
    entry_count = await session.scalar(
        select(func.count()).select_from(Entry).where(Entry.domain_id == domain_id)
    ) or 0
    summary_count = await session.scalar(
        select(func.count()).select_from(Summary).where(Summary.domain_id == domain_id)
    ) or 0
    pending_proposals = await session.scalar(
        select(func.count()).select_from(Proposal).where(
            Proposal.domain_id == domain_id, Proposal.status == "pending"
        )
    ) or 0
    beliefs_in = await asyncio.to_thread(rms_api.count_beliefs, domain_id, "IN", user.visible_tags)
    beliefs_out = await asyncio.to_thread(rms_api.count_beliefs, domain_id, "OUT", user.visible_tags)
    nogoods = await asyncio.to_thread(rms_api.count_nogoods, domain_id)
    return {
        "domain_id": str(domain_id),
        "source_count": source_count,
        "entry_count": entry_count,
        "summary_count": summary_count,
        "pending_proposals": pending_proposals,
        "beliefs_in": beliefs_in,
        "beliefs_out": beliefs_out,
        "nogoods": nogoods,
    }


@router.get("/issues")
async def find_issues(domain_id: UUID, user: UserInfo = Depends(verify_auth_or_public)):
    """Find issues in the belief network: gated beliefs and negative candidates."""
    vt = user.visible_tags
    gated = await asyncio.to_thread(rms_api.list_gated, domain_id, visible_to=vt)
    negative = await asyncio.to_thread(rms_api.list_negative_candidates, domain_id, visible_to=vt)
    return {"gated": gated, "negative": negative}


# --- Proposal endpoints (must be before /beliefs/{node_id} to avoid path capture) ---


def _node_result(domain_id: UUID, node_id: str, visible_to, fn) -> dict:
    """Run an rms_api node read, mapping lookup/permission failures to error markers.

    Used by batch/neighborhood reads so that one missing or filtered node does
    not fail the whole request (agents would otherwise re-issue per-node calls).
    """
    try:
        return fn(domain_id, node_id, visible_to=visible_to)
    except KeyError:
        return {"id": node_id, "error": "not found"}
    except PermissionError:
        return {"id": node_id, "error": "access denied"}


def _batch_nodes(domain_id: UUID, node_ids: list[str], visible_to) -> list[dict]:
    """Fetch several nodes with a single network/dispatch entry point."""
    return [_node_result(domain_id, nid, visible_to, rms_api.show_node) for nid in node_ids]


@router.get("/beliefs/batch")
async def get_beliefs_batch(
    domain_id: UUID,
    node_ids: str = Query(..., description="Comma-separated belief IDs"),
    user: UserInfo = Depends(verify_auth_or_public),
):
    """Fetch many beliefs in one request.

    Replaces the agent pattern of one `get_belief` call per node (each costing
    a fresh connection, an auth lookup, and a full round trip).
    """
    requested = [nid.strip() for nid in node_ids.split(",") if nid.strip()]
    if not requested:
        raise HTTPException(status_code=422, detail="node_ids must contain at least one ID")
    if len(requested) > MAX_BATCH_NODES:
        raise HTTPException(
            status_code=422,
            detail=f"node_ids accepts at most {MAX_BATCH_NODES} IDs per request",
        )
    nodes = await asyncio.to_thread(_batch_nodes, domain_id, requested, user.visible_tags)
    found = sum(1 for n in nodes if "error" not in n)
    return {"items": nodes, "requested": len(requested), "found": found}


@router.get("/beliefs/{node_id}/neighborhood")
async def belief_neighborhood(
    domain_id: UUID,
    node_id: str,
    depth: int = 1,
    user: UserInfo = Depends(verify_auth_or_public),
):
    """A belief plus its justification antecedents and dependents, in one call.

    Replaces the agent pattern of fetching a belief and then one call per
    antecedent/dependent to assemble context.
    """
    depth = max(1, min(depth, MAX_NEIGHBORHOOD_DEPTH))
    center = _node_result(domain_id, node_id, user.visible_tags, rms_api.show_node)
    if "error" in center:
        return center
    center_dependents = set(center.get("dependents", []))
    visited = {node_id}
    antecedents: list[dict] = []
    dependents: list[dict] = []
    frontier: list[dict] = [center]
    for _ in range(depth):
        next_frontier: set[str] = set()
        for node in frontier:
            for j in node.get("justifications", []):
                for ref in list(j.get("antecedents", [])) + list(j.get("outlist", [])):
                    if ref not in visited:
                        visited.add(ref)
                        next_frontier.add(ref)
            for dep in node.get("dependents", []):
                if dep not in visited:
                    visited.add(dep)
                    next_frontier.add(dep)
        if not next_frontier:
            break
        fetched = await asyncio.to_thread(_batch_nodes, domain_id, sorted(next_frontier), user.visible_tags)
        frontier = []
        for n in fetched:
            if "error" in n:
                continue
            if n["id"] in center_dependents:
                dependents.append(n)
            else:
                antecedents.append(n)
            frontier.append(n)
    return {
        "belief": center,
        "antecedents": antecedents,
        "dependents": dependents,
        "depth": depth,
    }


@router.get("/beliefs/{node_id}/full")
async def get_belief_full(
    domain_id: UUID,
    node_id: str,
    user: UserInfo = Depends(verify_auth_or_public),
):
    """A belief and its explanation together, in one request.

    Decomposes the MCP `explain_belief` composite read (previously two REST
    calls) into a single server-side read pair.
    """
    belief = _node_result(domain_id, node_id, user.visible_tags, rms_api.show_node)
    if "error" in belief:
        return belief
    explanation = _node_result(domain_id, node_id, user.visible_tags, rms_api.explain_node)
    return {"belief": belief, "explanation": explanation}


async def _validate_tags(
    tags: list[str],
    domain_id: UUID,
    user: UserInfo,
    session: AsyncSession,
) -> None:
    """Validate proposed tags against domain allowlist and user writable_tags."""
    if not tags:
        return
    result = await session.execute(select(Domain.allowed_tags).where(Domain.id == domain_id))
    row = result.first()
    if not row:
        raise HTTPException(status_code=404, detail="Domain not found")
    allowed = row.allowed_tags or []
    if allowed:
        invalid = set(tags) - set(allowed)
        if invalid:
            raise HTTPException(status_code=400, detail=f"Tags not in domain allowlist: {sorted(invalid)}")
    if user.role != Role.ADMIN and user.writable_tags is not None:
        forbidden = set(tags) - set(user.writable_tags)
        if forbidden:
            raise HTTPException(status_code=403, detail=f"You lack writable_tags for: {sorted(forbidden)}")


class ProposalCreate(BaseModel):
    proposal_type: str
    target_node_id: str | None = None
    proposed_text: str | None = None
    proposed_tags: list[str] | None = None
    rationale: str | None = None


class ProposalReview(BaseModel):
    status: str
    review_notes: str | None = None


@router.post(
    "/beliefs/propose",
    dependencies=[Depends(require_action(Action.PROPOSE_BELIEFS))],
)
async def propose_belief(
    domain_id: UUID,
    data: ProposalCreate,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Create a belief change proposal."""
    if data.proposal_type not in ("add", "retract", "nogood", "modify"):
        raise HTTPException(status_code=400, detail=f"Invalid proposal_type: {data.proposal_type}")
    if data.proposal_type == "add" and not data.proposed_text:
        raise HTTPException(status_code=400, detail="proposed_text is required for 'add' proposals")
    if data.proposal_type in ("retract", "modify") and not data.target_node_id:
        raise HTTPException(status_code=400, detail="target_node_id is required for 'retract'/'modify' proposals")
    if data.proposal_type == "modify" and not data.proposed_text:
        raise HTTPException(status_code=400, detail="proposed_text is required for 'modify' proposals")

    user = request.state.user
    tags = sorted(set(data.proposed_tags)) if data.proposed_tags else []
    if tags:
        await _validate_tags(tags, domain_id, user, session)

    snapshot = None
    impact = None
    if data.target_node_id and data.proposal_type in ("retract", "modify"):
        try:
            node_info = await asyncio.to_thread(rms_api.show_node, domain_id, data.target_node_id)
            snapshot = {
                "truth_value": node_info.get("truth_value"),
                "text": node_info.get("text"),
            }
        except (KeyError, PermissionError):
            pass
        try:
            impact = await asyncio.to_thread(rms_api.what_if_retract, domain_id, data.target_node_id)
        except (KeyError, PermissionError):
            pass

    proposal = Proposal(
        domain_id=domain_id,
        proposal_type=data.proposal_type,
        target_node_id=data.target_node_id,
        proposed_text=data.proposed_text,
        proposed_tags=tags,
        rationale=data.rationale,
        proposed_by=user.identity,
        snapshot_json=snapshot,
        impact_json=impact,
    )
    staled_ids = []
    if data.target_node_id:
        stale_result = await session.execute(
            select(Proposal).where(
                Proposal.domain_id == domain_id,
                Proposal.target_node_id == data.target_node_id,
                Proposal.proposal_type == data.proposal_type,
                Proposal.status == "pending",
            )
        )
        now = datetime.now(timezone.utc)
        for old in stale_result.scalars().all():
            old.status = "stale"
            old.reviewed_by = "system:auto-stale"
            old.reviewed_at = now
            staled_ids.append(str(old.id))

    session.add(proposal)
    await session.commit()
    await session.refresh(proposal)
    fire_audit(audit_log(
        actor=user.identity,
        action="proposal.create",
        resource_type="proposal",
        resource_id=str(proposal.id),
        domain_id=domain_id,
        after_state={"proposal_type": data.proposal_type, "target_node_id": data.target_node_id, "proposed_text": data.proposed_text},
    ))
    result = {
        "id": str(proposal.id),
        "proposal_type": proposal.proposal_type,
        "status": proposal.status,
        "proposed_by": proposal.proposed_by,
        "created_at": proposal.created_at.isoformat(),
    }
    if impact:
        result["impact_json"] = impact
    if staled_ids:
        result["staled"] = staled_ids
    return result


@router.get("/beliefs/proposed")
async def list_proposals(
    domain_id: UUID,
    status: str | None = "pending",
    limit: int = 50,
    offset: int = 0,
    session: AsyncSession = Depends(get_session),
):
    """List belief change proposals."""
    limit, offset = _clamp_pagination(limit, offset)
    base = select(Proposal).where(Proposal.domain_id == domain_id)
    if status:
        base = base.where(Proposal.status == status)
    total_result = await session.execute(select(func.count()).select_from(base.subquery()))
    total = total_result.scalar() or 0
    result = await session.execute(base.order_by(Proposal.created_at.desc()).limit(limit).offset(offset))
    return {
        "items": [
            {
                "id": str(p.id),
                "proposal_type": p.proposal_type,
                "target_node_id": p.target_node_id,
                "proposed_text": p.proposed_text,
                "proposed_tags": p.proposed_tags or [],
                "rationale": p.rationale,
                "proposed_by": p.proposed_by,
                "status": p.status,
                "impact_json": p.impact_json,
                "result_json": p.result_json,
                "review_notes": p.review_notes,
                "reviewed_by": p.reviewed_by,
                "reviewed_at": p.reviewed_at.isoformat() if p.reviewed_at else None,
                "created_at": p.created_at.isoformat(),
            }
            for p in result.scalars().all()
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.get(
    "/beliefs/proposed/{proposal_id}",
    dependencies=[Depends(verify_auth)],
)
async def get_proposal(
    domain_id: UUID,
    proposal_id: UUID,
    session: AsyncSession = Depends(get_session),
):
    """Get a single proposal by ID."""
    result = await session.execute(
        select(Proposal).where(Proposal.id == proposal_id, Proposal.domain_id == domain_id)
    )
    proposal = result.scalar_one_or_none()
    if not proposal:
        raise HTTPException(status_code=404, detail="Proposal not found")
    return {
        "id": str(proposal.id),
        "proposal_type": proposal.proposal_type,
        "target_node_id": proposal.target_node_id,
        "proposed_text": proposal.proposed_text,
        "proposed_tags": proposal.proposed_tags or [],
        "rationale": proposal.rationale,
        "proposed_by": proposal.proposed_by,
        "status": proposal.status,
        "snapshot_json": proposal.snapshot_json,
        "impact_json": proposal.impact_json,
        "result_json": proposal.result_json,
        "review_notes": proposal.review_notes,
        "reviewed_by": proposal.reviewed_by,
        "reviewed_at": proposal.reviewed_at.isoformat() if proposal.reviewed_at else None,
        "created_at": proposal.created_at.isoformat(),
    }


def _check_drift(domain_id: UUID, proposal: Proposal) -> str | None:
    """Check if the target node has drifted since the proposal was created.

    Returns a drift reason string if drifted, None if OK to apply.
    """
    snapshot = proposal.snapshot_json or {}
    target = proposal.target_node_id

    if proposal.proposal_type == "add":
        if not target:
            return None
        try:
            rms_api.show_node(domain_id, target)
            return f"Node '{target}' already exists"
        except (KeyError, PermissionError):
            return None

    if proposal.proposal_type in ("retract", "modify"):
        try:
            node_info = rms_api.show_node(domain_id, target)
        except KeyError:
            return f"Node '{target}' no longer exists"
        except PermissionError:
            return f"Node '{target}' is not accessible"

        if proposal.proposal_type == "retract" and node_info.get("truth_value") == "OUT":
            return f"Node '{target}' is already OUT"

        if snapshot.get("truth_value") and node_info.get("truth_value") != snapshot["truth_value"]:
            return (
                f"Truth value drifted: was {snapshot['truth_value']}, "
                f"now {node_info.get('truth_value')}"
            )

        if snapshot.get("text") and node_info.get("text") != snapshot["text"]:
            return "Node text changed since proposal"

    if proposal.proposal_type == "nogood":
        node_ids = snapshot.get("node_ids", [])
        if not node_ids and target:
            node_ids = [n.strip() for n in target.split(",")]
        for nid in node_ids:
            try:
                rms_api.show_node(domain_id, nid)
            except KeyError:
                return f"Node '{nid}' no longer exists"
            except PermissionError:
                return f"Node '{nid}' is not accessible"

    return None


def _apply_mutation(domain_id: UUID, proposal: Proposal) -> dict:
    """Apply the proposed mutation to the belief network. Returns the result."""
    if proposal.proposal_type == "retract":
        return rms_api.retract_node(domain_id, proposal.target_node_id)

    if proposal.proposal_type == "add":
        if not proposal.target_node_id:
            raise ValueError("add proposal requires target_node_id as the new node ID")
        return rms_api.add_node(domain_id, proposal.target_node_id, proposal.proposed_text or "")

    if proposal.proposal_type == "modify":
        return rms_api.update_node(domain_id, proposal.target_node_id, text=proposal.proposed_text)

    if proposal.proposal_type == "nogood":
        node_ids = (proposal.snapshot_json or {}).get("node_ids", [])
        if not node_ids and proposal.target_node_id:
            node_ids = [n.strip() for n in proposal.target_node_id.split(",")]
        return rms_api.add_nogood(domain_id, node_ids)

    raise ValueError(f"Unknown proposal_type: {proposal.proposal_type}")


@router.put(
    "/beliefs/proposed/{proposal_id}",
    dependencies=[Depends(require_action(Action.REVIEW_PROPOSALS))],
)
async def review_proposal(
    domain_id: UUID,
    proposal_id: UUID,
    data: ProposalReview,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Accept or reject a proposal (reviewer role only).

    On accept, the proposed mutation is applied to the belief network after
    drift re-validation. If the target has drifted, the proposal is marked
    stale instead.
    """
    if data.status not in ("approved", "rejected"):
        raise HTTPException(status_code=400, detail=f"Invalid status: {data.status}. Must be 'approved' or 'rejected'.")

    result = await session.execute(
        select(Proposal).where(Proposal.id == proposal_id, Proposal.domain_id == domain_id)
    )
    proposal = result.scalar_one_or_none()
    if not proposal:
        raise HTTPException(status_code=404, detail="Proposal not found")
    if proposal.status != "pending":
        raise HTTPException(status_code=409, detail=f"Proposal already {proposal.status}")

    user = request.state.user
    now = datetime.now(timezone.utc)

    if data.status == "rejected":
        proposal.status = "rejected"
        proposal.review_notes = data.review_notes
        proposal.reviewed_by = user.identity
        proposal.reviewed_at = now
        await session.commit()
        fire_audit(audit_log(
            actor=user.identity,
            action="proposal.reject",
            resource_type="proposal",
            resource_id=str(proposal.id),
            domain_id=domain_id,
            before_state={"status": "pending"},
            after_state={"status": "rejected", "review_notes": data.review_notes},
        ))
        return {
            "id": str(proposal.id),
            "status": proposal.status,
            "review_notes": proposal.review_notes,
            "reviewed_by": proposal.reviewed_by,
            "reviewed_at": proposal.reviewed_at.isoformat(),
        }

    drift_reason = await asyncio.to_thread(_check_drift, domain_id, proposal)
    if drift_reason:
        proposal.status = "stale"
        proposal.review_notes = data.review_notes
        proposal.reviewed_by = user.identity
        proposal.reviewed_at = now
        proposal.result_json = {"drift": drift_reason}
        await session.commit()
        fire_audit(audit_log(
            actor=user.identity,
            action="proposal.stale",
            resource_type="proposal",
            resource_id=str(proposal.id),
            domain_id=domain_id,
            before_state={"status": "pending"},
            after_state={"status": "stale", "drift": drift_reason},
        ))
        return {
            "id": str(proposal.id),
            "status": "stale",
            "applied": False,
            "drift": drift_reason,
            "reviewed_by": proposal.reviewed_by,
            "reviewed_at": proposal.reviewed_at.isoformat(),
        }

    try:
        mutation_result = await asyncio.to_thread(_apply_mutation, domain_id, proposal)
    except Exception as e:
        raise HTTPException(
            status_code=500,
            detail=f"Mutation failed (proposal remains pending for retry): {e}",
        )

    proposal.status = "approved"
    proposal.review_notes = data.review_notes
    proposal.reviewed_by = user.identity
    proposal.reviewed_at = now
    proposal.result_json = mutation_result
    await session.commit()
    fire_audit(audit_log(
        actor=user.identity,
        action="proposal.approve",
        resource_type="proposal",
        resource_id=str(proposal.id),
        domain_id=domain_id,
        before_state={"status": "pending"},
        after_state={"status": "approved"},
    ))
    return {
        "id": str(proposal.id),
        "status": proposal.status,
        "applied": True,
        "result": mutation_result,
        "review_notes": proposal.review_notes,
        "reviewed_by": proposal.reviewed_by,
        "reviewed_at": proposal.reviewed_at.isoformat(),
    }


@router.delete(
    "/beliefs/proposed/{proposal_id}",
    dependencies=[Depends(require_action(Action.PROPOSE_BELIEFS))],
)
async def withdraw_proposal(
    domain_id: UUID,
    proposal_id: UUID,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Withdraw a pending proposal (proposer action)."""
    result = await session.execute(
        select(Proposal).where(Proposal.id == proposal_id, Proposal.domain_id == domain_id)
    )
    proposal = result.scalar_one_or_none()
    if not proposal:
        raise HTTPException(status_code=404, detail="Proposal not found")
    if proposal.status != "pending":
        raise HTTPException(status_code=409, detail=f"Proposal already {proposal.status}")

    user = request.state.user
    if proposal.proposed_by != user.identity:
        raise HTTPException(status_code=403, detail="Only the proposer can withdraw")

    proposal.status = "withdrawn"
    proposal.reviewed_by = user.identity
    proposal.reviewed_at = datetime.now(timezone.utc)
    await session.commit()
    fire_audit(audit_log(
        actor=user.identity,
        action="proposal.withdraw",
        resource_type="proposal",
        resource_id=str(proposal.id),
        domain_id=domain_id,
        before_state={"status": "pending"},
        after_state={"status": "withdrawn"},
    ))
    return {
        "id": str(proposal.id),
        "status": proposal.status,
    }


@router.get("/beliefs/{node_id}")
async def get_belief(domain_id: UUID, node_id: str, user: UserInfo = Depends(verify_auth_or_public)):
    try:
        result = await asyncio.to_thread(rms_api.show_node, domain_id, node_id, visible_to=user.visible_tags)
    except KeyError:
        return {"error": "Belief not found", "id": node_id}
    except PermissionError:
        return {"error": "Access denied", "id": node_id}
    return result


@router.get("/beliefs/{node_id}/explain")
async def explain_belief(domain_id: UUID, node_id: str, user: UserInfo = Depends(verify_auth_or_public)):
    try:
        result = await asyncio.to_thread(rms_api.explain_node, domain_id, node_id, visible_to=user.visible_tags)
    except KeyError:
        return {"error": "Belief not found", "id": node_id}
    except PermissionError:
        return {"error": "Access denied", "id": node_id}
    return result


@router.get("/beliefs/{node_id}/what-if")
async def what_if_belief(domain_id: UUID, node_id: str, action: str = "retract"):
    if action == "assert":
        result = await asyncio.to_thread(rms_api.what_if_assert, domain_id, node_id)
    else:
        result = await asyncio.to_thread(rms_api.what_if_retract, domain_id, node_id)
    return result


@router.get("/search")
async def search(
    domain_id: UUID,
    q: str = Query(..., min_length=1),
    user: UserInfo = Depends(verify_auth_or_public),
    session: AsyncSession = Depends(get_session),
):
    """Full-text search across entries, beliefs, and source chunks.

    Uses OR-based tsquery with ts_rank_cd ranking on PostgreSQL,
    LIKE-based OR search on SQLite.
    """
    # Search entries
    entry_text = "coalesce(title, '') || ' ' || content"
    ew, eo, ep = fts_clause(entry_text, q)
    ep["pid"] = str(domain_id)
    order_clause = f"ORDER BY {eo}" if eo else ""
    entry_results = await session.execute(
        text(
            f"SELECT id, title, topic FROM entries "
            f"WHERE domain_id = :pid AND {ew} "
            f"{order_clause} LIMIT 20"
        ),
        ep,
    )

    # Search RMS beliefs (routed through rms_api for SQLite compatibility)
    belief_rows = await asyncio.to_thread(rms_api.search_beliefs_fts, domain_id, q, 20, visible_to=user.visible_tags)

    # Search source chunks
    cw, co, cp = fts_clause("c.text", q)
    cp["pid"] = str(domain_id)
    chunk_order = f"ORDER BY {co}" if co else ""
    # Use substr() instead of left() for SQLite compatibility
    snippet_expr = "substr(c.text, 1, 500)" if settings.db_backend == "sqlite" else "left(c.text, 500)"
    chunk_results = await session.execute(
        text(
            f"SELECT c.id, c.section, s.slug AS source_slug, s.url AS source_url, "
            f"  s.title AS source_title, {snippet_expr} AS snippet "
            f"FROM source_chunks c "
            f"JOIN sources s ON s.id = c.source_id "
            f"WHERE c.domain_id = :pid AND {cw} "
            f"{chunk_order} LIMIT 20"
        ),
        cp,
    )

    return {
        "entries": [dict(r._mapping) for r in entry_results.all()],
        "beliefs": [{"id": b["id"], "text": b["text"], "truth_value": b.get("truth_value", "IN")} for b in belief_rows],
        "sources": [dict(r._mapping) for r in chunk_results.all()],
    }


@router.get("/deep-search")
async def deep_search(
    domain_id: UUID,
    q: str = Query(..., min_length=1),
):
    """Dual-path retrieval with IDF ranking — no LLM, just structured context.

    Runs the same retrieval strategy as the LLM-powered /ask endpoint:
    1. TMS belief search with IDF re-ranking (20 results)
    2. Source chunk FTS with IDF re-ranking (10 results)

    Returns pre-ranked, pre-formatted results ready for client-side synthesis.
    """
    from reasons_service.db.search import quick_belief_search, search_source_chunks

    (belief_ctx, belief_sources), (chunk_ctx, chunk_sources) = await asyncio.gather(
        asyncio.to_thread(quick_belief_search, domain_id, q, 20),
        asyncio.to_thread(search_source_chunks, domain_id, q, 10),
    )

    return {
        "query": q,
        "belief_context": belief_ctx,
        "chunk_context": chunk_ctx,
        "beliefs": [
            {"cite_key": s.cite_key, "label": s.label, "slug": s.slug,
             "url": s.url, "category": s.category}
            for s in belief_sources
        ],
        "sources": [
            {"cite_key": s.cite_key, "label": s.label, "slug": s.slug,
             "url": s.url, "category": s.category}
            for s in chunk_sources
        ],
        "belief_count": len(belief_sources),
        "source_count": len(chunk_sources),
    }


# --- Import endpoints ---


class SourceImport(BaseModel):
    slug: str
    url: str | None = None
    content: str
    word_count: int | None = None
    title: str | None = None
    description: str | None = None
    author: str | None = None
    content_type: str | None = None
    license: str | None = None


class SourcesImportRequest(BaseModel):
    sources: list[SourceImport]


class EntryImport(BaseModel):
    id: str
    topic: str
    title: str | None = None
    content: str
    path: str | None = None


class EntriesImportRequest(BaseModel):
    entries: list[EntryImport]


class SummaryImport(BaseModel):
    id: str
    topic: str
    title: str | None = None
    content: str
    path: str | None = None


class SummariesImportRequest(BaseModel):
    summaries: list[SummaryImport]


class ClaimImport(BaseModel):
    id: str
    text: str
    status: str = "IN"
    source: str | None = None
    source_hash: str | None = None


class ClaimsImportRequest(BaseModel):
    claims: list[ClaimImport]


@router.post("/import/sources", dependencies=[Depends(require_action(Action.MANAGE_SOURCES))])
async def import_sources(
    domain_id: UUID,
    data: SourcesImportRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Bulk import or update sources from a file-based expert repo."""
    imported = 0
    updated = 0
    unchanged = 0
    user = request.state.user

    for s in data.sources:
        existing = await session.execute(
            select(Source).where(Source.domain_id == domain_id, Source.slug == s.slug)
        )
        source = existing.scalar_one_or_none()
        if source is not None:
            if source.content == s.content and source.title == s.title:
                unchanged += 1
                continue
            source.content = s.content
            source.word_count = s.word_count
            source.title = s.title
            source.description = s.description
            source.author = s.author
            source.content_type = s.content_type
            source.url = s.url
            source.license = s.license
            await session.execute(
                SourceChunk.__table__.delete().where(SourceChunk.source_id == source.id)
            )
            await session.flush()
            for c in chunk_markdown(s.content):
                session.add(SourceChunk(
                    domain_id=domain_id,
                    source_id=source.id,
                    chunk_index=c["chunk_index"],
                    section=c["section"],
                    text=c["text"],
                ))
            updated += 1
            continue
        source = Source(
            domain_id=domain_id,
            slug=s.slug,
            url=s.url,
            content=s.content,
            word_count=s.word_count,
            title=s.title,
            description=s.description,
            author=s.author,
            content_type=s.content_type,
            license=s.license,
            added_by=user.identity,
        )
        session.add(source)
        await session.flush()

        for c in chunk_markdown(s.content):
            session.add(SourceChunk(
                domain_id=domain_id,
                source_id=source.id,
                chunk_index=c["chunk_index"],
                section=c["section"],
                text=c["text"],
            ))
        imported += 1

    await session.commit()
    fire_audit(audit_log(
        actor=request.state.user.identity,
        action="import.sources",
        resource_type="import",
        domain_id=domain_id,
        metadata={"imported": imported, "updated": updated, "unchanged": unchanged},
    ))
    return {"imported": imported, "updated": updated, "unchanged": unchanged}


@router.post("/import/entries", dependencies=[Depends(require_action(Action.EDIT_BELIEFS))])
async def import_entries(
    domain_id: UUID,
    data: EntriesImportRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Bulk import or update entries from a file-based expert repo."""
    imported = 0
    updated = 0
    unchanged = 0
    linked = 0

    # Pre-load source slug→id map for auto-matching
    source_result = await session.execute(
        select(Source.slug, Source.id).where(Source.domain_id == domain_id)
    )
    source_map = {row.slug: row.id for row in source_result.all()}

    for e in data.entries:
        existing = await session.execute(
            select(Entry).where(Entry.domain_id == domain_id, Entry.id == e.id)
        )
        entry = existing.scalar_one_or_none()
        if entry is not None:
            if entry.content == e.content and entry.title == e.title and entry.topic == e.topic:
                unchanged += 1
            else:
                entry.topic = e.topic
                entry.title = e.title
                entry.content = e.content
                if e.path:
                    entry.metadata_ = {"imported_from": e.path}
                updated += 1
        else:
            entry = Entry(
                id=e.id,
                domain_id=domain_id,
                topic=e.topic,
                title=e.title,
                content=e.content,
                metadata_={"imported_from": e.path} if e.path else None,
            )
            session.add(entry)
            imported += 1

            if e.topic in source_map:
                await session.flush()
                await session.execute(
                    insert(entry_sources).values(
                        entry_id=e.id,
                        entry_domain_id=domain_id,
                        source_id=source_map[e.topic],
                    )
                )
                linked += 1

    await session.commit()
    fire_audit(audit_log(
        actor=request.state.user.identity,
        action="import.entries",
        resource_type="import",
        domain_id=domain_id,
        metadata={"imported": imported, "updated": updated, "unchanged": unchanged, "linked": linked},
    ))
    return {"imported": imported, "updated": updated, "unchanged": unchanged, "linked": linked}


@router.post("/import/summaries", dependencies=[Depends(require_action(Action.EDIT_BELIEFS))])
async def import_summaries(
    domain_id: UUID,
    data: SummariesImportRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Bulk import or update summaries from a file-based expert repo."""
    imported = 0
    updated = 0
    unchanged = 0
    linked = 0

    source_result = await session.execute(
        select(Source.slug, Source.id).where(Source.domain_id == domain_id)
    )
    source_map = {row.slug: row.id for row in source_result.all()}

    for s in data.summaries:
        existing = await session.execute(
            select(Summary).where(Summary.domain_id == domain_id, Summary.id == s.id)
        )
        summary = existing.scalar_one_or_none()
        if summary is not None:
            if summary.content == s.content and summary.title == s.title and summary.topic == s.topic:
                unchanged += 1
            else:
                summary.topic = s.topic
                summary.title = s.title
                summary.content = s.content
                if s.path:
                    summary.metadata_ = {"imported_from": s.path}
                updated += 1
        else:
            summary = Summary(
                id=s.id,
                domain_id=domain_id,
                topic=s.topic,
                title=s.title,
                content=s.content,
                metadata_={"imported_from": s.path} if s.path else None,
            )
            session.add(summary)
            imported += 1

            if s.topic in source_map:
                await session.flush()
                await session.execute(
                    insert(summary_sources).values(
                        summary_id=s.id,
                        summary_domain_id=domain_id,
                        source_id=source_map[s.topic],
                    )
                )
                linked += 1

    await session.commit()
    fire_audit(audit_log(
        actor=request.state.user.identity,
        action="import.summaries",
        resource_type="import",
        domain_id=domain_id,
        metadata={"imported": imported, "updated": updated, "unchanged": unchanged, "linked": linked},
    ))
    return {"imported": imported, "updated": updated, "unchanged": unchanged, "linked": linked}


@router.post("/import/beliefs", dependencies=[Depends(require_action(Action.EDIT_BELIEFS))])
async def import_beliefs(
    domain_id: UUID,
    data: ClaimsImportRequest,
    request: Request,
):
    """Bulk import or update beliefs in RMS from a file-based expert repo."""

    def _do_import():
        imported = 0
        updated = 0
        unchanged = 0

        existing_status = rms_api.get_status(domain_id)
        existing_map = {n["id"]: n for n in existing_status["nodes"]}

        for c in data.claims:
            if c.id in existing_map:
                old = existing_map[c.id]
                if old.get("text") == c.text and old.get("truth_value", old.get("status")) == c.status:
                    unchanged += 1
                    continue
                rms_api.update_node(domain_id, c.id, text=c.text, source=c.source or "")
                current_status = old.get("truth_value", old.get("status"))
                if c.status == "OUT" and current_status != "OUT":
                    rms_api.retract_node(domain_id, c.id)
                elif c.status == "IN" and current_status == "OUT":
                    rms_api.assert_node(domain_id, c.id)
                updated += 1
                continue

            rms_api.add_node(
                domain_id,
                node_id=c.id,
                text=c.text,
                source=c.source or "",
            )

            if c.status == "OUT":
                rms_api.retract_node(domain_id, c.id)

            imported += 1

        return {"imported": imported, "updated": updated, "unchanged": unchanged}

    result = await asyncio.to_thread(_do_import)
    fire_audit(audit_log(
        actor=request.state.user.identity,
        action="import.beliefs",
        resource_type="import",
        domain_id=domain_id,
        metadata=result,
    ))
    return result


@router.post("/link-entries-sources", dependencies=[Depends(require_action(Action.MANAGE_SOURCES))])
async def link_entries_sources(
    domain_id: UUID,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Backfill entry-source links by matching entry.topic to source.slug.

    Also migrates any existing source_id FK values into the join table.
    """
    linked = 0
    already_linked = 0
    migrated = 0

    # 1. Migrate existing source_id FK values into join table
    entries_with_fk = await session.execute(
        select(Entry.id, Entry.domain_id, Entry.source_id)
        .where(Entry.domain_id == domain_id, Entry.source_id.isnot(None))
    )
    for row in entries_with_fk.all():
        existing = await session.execute(
            select(entry_sources.c.source_id).where(
                entry_sources.c.entry_id == row.id,
                entry_sources.c.entry_domain_id == row.domain_id,
                entry_sources.c.source_id == row.source_id,
            )
        )
        if existing.scalar_one_or_none() is None:
            await session.execute(
                insert(entry_sources).values(
                    entry_id=row.id,
                    entry_domain_id=row.domain_id,
                    source_id=row.source_id,
                )
            )
            migrated += 1

    # 2. Auto-match unlinked entries by topic == slug
    source_result = await session.execute(
        select(Source.slug, Source.id).where(Source.domain_id == domain_id)
    )
    source_map = {row.slug: row.id for row in source_result.all()}

    all_entries = await session.execute(
        select(Entry.id, Entry.domain_id, Entry.topic)
        .where(Entry.domain_id == domain_id)
    )
    for row in all_entries.all():
        if row.topic not in source_map:
            continue
        # Check if link already exists
        existing = await session.execute(
            select(entry_sources.c.source_id).where(
                entry_sources.c.entry_id == row.id,
                entry_sources.c.entry_domain_id == row.domain_id,
                entry_sources.c.source_id == source_map[row.topic],
            )
        )
        if existing.scalar_one_or_none() is not None:
            already_linked += 1
            continue
        await session.execute(
            insert(entry_sources).values(
                entry_id=row.id,
                entry_domain_id=row.domain_id,
                source_id=source_map[row.topic],
            )
        )
        linked += 1

    await session.commit()
    fire_audit(audit_log(
        actor=request.state.user.identity,
        action="import.link_entries",
        resource_type="import",
        domain_id=domain_id,
        metadata={"linked": linked, "migrated": migrated, "already_linked": already_linked},
    ))
    return {"linked": linked, "migrated": migrated, "already_linked": already_linked}


@router.post("/chunk-sources", dependencies=[Depends(require_action(Action.MANAGE_SOURCES))])
async def chunk_sources(
    domain_id: UUID,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Backfill source_chunks for all sources that haven't been chunked yet."""
    sources = await session.execute(
        select(Source).where(Source.domain_id == domain_id)
    )
    chunked = 0
    total_chunks = 0
    for source in sources.scalars().all():
        existing = await session.execute(
            select(SourceChunk).where(SourceChunk.source_id == source.id).limit(1)
        )
        if existing.scalar_one_or_none():
            continue
        chunks = chunk_markdown(source.content)
        for c in chunks:
            session.add(SourceChunk(
                domain_id=domain_id,
                source_id=source.id,
                chunk_index=c["chunk_index"],
                section=c["section"],
                text=c["text"],
            ))
        chunked += 1
        total_chunks += len(chunks)
    await session.commit()
    fire_audit(audit_log(
        actor=request.state.user.identity,
        action="import.chunk_sources",
        resource_type="import",
        domain_id=domain_id,
        metadata={"sources_chunked": chunked, "total_chunks": total_chunks},
    ))
    return {"sources_chunked": chunked, "total_chunks": total_chunks}


# --- Topic endpoints ---


@router.get("/topics")
async def list_topics(
    domain_id: UUID,
    limit: int = 50,
    offset: int = 0,
    session: AsyncSession = Depends(get_session),
):
    """List stored topics for a domain."""
    limit, offset = _clamp_pagination(limit, offset)
    base = select(Topic).where(Topic.domain_id == domain_id)
    total_result = await session.execute(select(func.count()).select_from(base.subquery()))
    total = total_result.scalar() or 0
    result = await session.execute(
        base.order_by(Topic.belief_count.desc()).limit(limit).offset(offset)
    )
    return {
        "items": [
            {
                "name": t.name,
                "label": t.label,
                "description": t.description,
                "belief_count": t.belief_count,
                "curated": t.curated,
            }
            for t in result.scalars().all()
        ],
        "total": total,
        "limit": limit,
        "offset": offset,
    }


@router.post("/topics/generate", dependencies=[Depends(require_action(Action.EDIT_BELIEFS))])
async def generate_topics(
    domain_id: UUID,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Generate topics from belief node IDs (word frequency) and store them.

    Replaces non-curated topics; keeps any manually curated ones.
    """
    raw = await asyncio.to_thread(rms_api.topics, domain_id, 50)

    existing = await session.execute(
        select(Topic).where(Topic.domain_id == domain_id)
    )
    existing_map = {t.name: t for t in existing.scalars().all()}

    generated = 0
    kept_curated = 0
    for item in raw.get("topics", []):
        name = item["topic"]
        count = item["count"]
        if name in existing_map:
            t = existing_map[name]
            if t.curated:
                t.belief_count = count
                kept_curated += 1
            else:
                t.belief_count = count
                generated += 1
        else:
            session.add(Topic(
                domain_id=domain_id,
                name=name,
                belief_count=count,
            ))
            generated += 1

    # Remove stale non-curated topics not in the new set
    new_names = {item["topic"] for item in raw.get("topics", [])}
    for name, t in existing_map.items():
        if name not in new_names and not t.curated:
            await session.delete(t)

    await session.commit()
    fire_audit(audit_log(
        actor=request.state.user.identity,
        action="topic.generate",
        resource_type="topic",
        domain_id=domain_id,
        metadata={"generated": generated, "kept_curated": kept_curated},
    ))
    return {"generated": generated, "kept_curated": kept_curated, "total_nodes": raw.get("total_nodes", 0)}


class TopicImport(BaseModel):
    name: str
    label: str | None = None
    description: str | None = None
    belief_count: int = 0


class TopicsImportRequest(BaseModel):
    topics: list[TopicImport]


@router.post("/import/topics", dependencies=[Depends(require_action(Action.EDIT_BELIEFS))])
async def import_topics(
    domain_id: UUID,
    data: TopicsImportRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Bulk import pre-curated topics."""
    imported = 0
    updated = 0

    existing = await session.execute(
        select(Topic).where(Topic.domain_id == domain_id)
    )
    existing_map = {t.name: t for t in existing.scalars().all()}

    for item in data.topics:
        if item.name in existing_map:
            t = existing_map[item.name]
            t.label = item.label
            t.description = item.description
            t.belief_count = item.belief_count
            t.curated = True
            updated += 1
        else:
            session.add(Topic(
                domain_id=domain_id,
                name=item.name,
                label=item.label,
                description=item.description,
                belief_count=item.belief_count,
                curated=True,
            ))
            imported += 1

    await session.commit()
    fire_audit(audit_log(
        actor=request.state.user.identity,
        action="import.topics",
        resource_type="import",
        domain_id=domain_id,
        metadata={"imported": imported, "updated": updated},
    ))
    return {"imported": imported, "updated": updated}



# --- Access tag management ---

tag_router = APIRouter(prefix="/api", tags=["access-control"])


@tag_router.get("/users/{email}/tags", dependencies=[Depends(verify_auth), Depends(require_action(Action.ADMIN))])
async def get_user_tags(email: str, session: AsyncSession = Depends(get_session)):
    """View a user's visible_tags and writable_tags."""
    result = await session.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    return {
        "email": user.email,
        "visible_tags": user.visible_tags or [],
        "writable_tags": user.writable_tags or [],
    }


class SetTagsRequest(BaseModel):
    visible_tags: list[str]


class SetWritableTagsRequest(BaseModel):
    writable_tags: list[str]


@tag_router.put("/users/{email}/tags", dependencies=[Depends(verify_auth), Depends(require_action(Action.ADMIN))])
async def set_user_tags(email: str, data: SetTagsRequest, request: Request, session: AsyncSession = Depends(get_session)):
    """Set a user's visible_tags (admin only)."""
    result = await session.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    before = {"visible_tags": user.visible_tags or []}
    user.visible_tags = sorted(set(data.visible_tags))
    await session.commit()
    fire_audit(audit_log(
        actor=request.state.user.identity,
        action="user.set_visible_tags",
        resource_type="user",
        resource_id=email,
        before_state=before,
        after_state={"visible_tags": user.visible_tags},
    ))
    return {"email": user.email, "visible_tags": user.visible_tags}


@tag_router.put("/users/{email}/writable-tags", dependencies=[Depends(verify_auth), Depends(require_action(Action.ADMIN))])
async def set_user_writable_tags(email: str, data: SetWritableTagsRequest, request: Request, session: AsyncSession = Depends(get_session)):
    """Set a user's writable_tags (admin only)."""
    result = await session.execute(select(User).where(User.email == email))
    user = result.scalar_one_or_none()
    if not user:
        raise HTTPException(status_code=404, detail="User not found")
    before = {"writable_tags": user.writable_tags or []}
    user.writable_tags = sorted(set(data.writable_tags))
    await session.commit()
    fire_audit(audit_log(
        actor=request.state.user.identity,
        action="user.set_writable_tags",
        resource_type="user",
        resource_id=email,
        before_state=before,
        after_state={"writable_tags": user.writable_tags},
    ))
    return {"email": user.email, "writable_tags": user.writable_tags}


# --- Domain allowed-tags management ---


class SetAllowedTagsRequest(BaseModel):
    allowed_tags: list[str]


@tag_router.get(
    "/domains/{domain_id}/allowed-tags",
    dependencies=[Depends(verify_auth), Depends(require_action(Action.ADMIN))],
)
async def get_allowed_tags(domain_id: UUID, session: AsyncSession = Depends(get_session)):
    """List valid tags for a domain."""
    result = await session.execute(select(Domain).where(Domain.id == domain_id))
    domain = result.scalar_one_or_none()
    if not domain:
        raise HTTPException(status_code=404, detail="Domain not found")
    return {"domain_id": str(domain_id), "allowed_tags": domain.allowed_tags or []}


@tag_router.put(
    "/domains/{domain_id}/allowed-tags",
    dependencies=[Depends(verify_auth), Depends(require_action(Action.ADMIN))],
)
async def set_allowed_tags(domain_id: UUID, data: SetAllowedTagsRequest, request: Request, session: AsyncSession = Depends(get_session)):
    """Set the tag allowlist for a domain (admin only)."""
    result = await session.execute(select(Domain).where(Domain.id == domain_id))
    domain = result.scalar_one_or_none()
    if not domain:
        raise HTTPException(status_code=404, detail="Domain not found")
    before = {"allowed_tags": domain.allowed_tags or []}
    domain.allowed_tags = sorted(set(data.allowed_tags))
    await session.commit()
    fire_audit(audit_log(
        actor=request.state.user.identity,
        action="domain.set_allowed_tags",
        resource_type="domain",
        resource_id=str(domain_id),
        domain_id=domain_id,
        before_state=before,
        after_state={"allowed_tags": domain.allowed_tags},
    ))
    return {"domain_id": str(domain_id), "allowed_tags": domain.allowed_tags}


@tag_router.get(
    "/domains/{domain_id}/tags/audit",
    dependencies=[Depends(verify_auth), Depends(require_action(Action.ADMIN))],
)
async def audit_tags(domain_id: UUID, session: AsyncSession = Depends(get_session)):
    """Audit tag usage: find orphans, mismatches, and misconfigured users."""
    result = await session.execute(select(Domain).where(Domain.id == domain_id))
    domain = result.scalar_one_or_none()
    if not domain:
        raise HTTPException(status_code=404, detail="Domain not found")

    allowed = set(domain.allowed_tags or [])

    # Tags on beliefs
    all_nodes = await asyncio.to_thread(rms_api.list_nodes, domain_id)
    belief_tags: set[str] = set()
    for node in all_nodes.get("nodes", []):
        belief_tags.update(node.get("metadata", {}).get("access_tags", []))

    # Tags on users
    users_result = await session.execute(select(User))
    all_users = users_result.scalars().all()
    user_visible_tags: set[str] = set()
    user_writable_tags: set[str] = set()
    writable_exceeds_visible = []
    for u in all_users:
        vt = set(u.visible_tags or [])
        wt = set(u.writable_tags or [])
        user_visible_tags.update(vt)
        user_writable_tags.update(wt)
        excess = wt - vt
        if excess:
            writable_exceeds_visible.append({"email": u.email, "excess_tags": sorted(excess)})

    return {
        "domain_id": str(domain_id),
        "allowed_tags": sorted(allowed),
        "belief_tags_not_in_allowlist": sorted(belief_tags - allowed) if allowed else [],
        "user_visible_tags_not_in_allowlist": sorted(user_visible_tags - allowed) if allowed else [],
        "user_writable_tags_not_in_allowlist": sorted(user_writable_tags - allowed) if allowed else [],
        "allowed_tags_unused": sorted(allowed - belief_tags - user_visible_tags - user_writable_tags),
        "users_writable_exceeds_visible": writable_exceeds_visible,
        "belief_tags_in_use": sorted(belief_tags),
        "user_visible_tags_in_use": sorted(user_visible_tags),
        "user_writable_tags_in_use": sorted(user_writable_tags),
    }


class SetBeliefTagsRequest(BaseModel):
    access_tags: list[str]


@router.put("/beliefs/{node_id}/tags", dependencies=[Depends(require_action(Action.ADMIN))])
async def set_belief_tags(
    domain_id: UUID,
    node_id: str,
    data: SetBeliefTagsRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
):
    """Set access_tags on a belief (admin only). Validates against domain allowlist."""
    user = request.state.user
    tags = sorted(set(data.access_tags))
    await _validate_tags(tags, domain_id, user, session)
    try:
        existing = await asyncio.to_thread(rms_api.trace_access_tags, domain_id, node_id)
        before_tags = existing.get("direct_tags", [])
    except Exception:
        before_tags = None
    try:
        result = await asyncio.to_thread(rms_api.set_access_tags, domain_id, node_id, tags)
    except KeyError:
        raise HTTPException(status_code=404, detail=f"Belief not found: {node_id}")
    fire_audit(audit_log(
        actor=user.identity,
        action="belief.set_tags",
        resource_type="belief",
        resource_id=node_id,
        domain_id=domain_id,
        before_state={"access_tags": before_tags} if before_tags is not None else None,
        after_state={"access_tags": tags},
    ))
    return result


@router.get("/beliefs/{node_id}/tags")
async def get_belief_tags(domain_id: UUID, node_id: str, user: UserInfo = Depends(verify_auth_or_public)):
    """Get access_tags for a belief, including inherited tags from dependencies."""
    try:
        result = await asyncio.to_thread(rms_api.trace_access_tags, domain_id, node_id, visible_to=user.visible_tags)
    except KeyError:
        return {"error": "Belief not found", "id": node_id}
    except PermissionError:
        return {"error": "Access denied", "id": node_id}
    return result
