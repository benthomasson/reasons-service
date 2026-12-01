"""API key management endpoints."""

import hashlib
import secrets
from datetime import datetime, timezone
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from reasons_service.db.connection import get_session
from reasons_service.db.models import ApiKey
from reasons_service.rbac import Action, Role, require_action

router = APIRouter(prefix="/api/keys", tags=["api-keys"])


class CreateKeyRequest(BaseModel):
    name: str
    role: str = "editor"
    scopes: list[str] = []
    domain_ids: list[str] = ["*"]
    expires_in_days: int | None = None


class CreateKeyResponse(BaseModel):
    id: str
    name: str
    key: str
    role: str
    scopes: list[str]
    domain_ids: list[str]
    created_at: str


class KeyInfo(BaseModel):
    id: str
    name: str
    role: str
    scopes: list[str]
    domain_ids: list[str]
    created_by: str
    revoked: bool
    last_used_at: str | None
    expires_at: str | None
    created_at: str


@router.post("", dependencies=[Depends(require_action(Action.ADMIN))])
async def create_api_key(
    data: CreateKeyRequest,
    request: Request,
    session: AsyncSession = Depends(get_session),
) -> CreateKeyResponse:
    valid_roles = {Role.ADMIN, Role.EDITOR, Role.READER, Role.REVIEWER}
    if data.role not in valid_roles:
        raise HTTPException(400, f"Invalid role '{data.role}'. Must be one of: {', '.join(sorted(valid_roles))}")

    valid_scopes = {a.value for a in Action}
    for s in data.scopes:
        if s not in valid_scopes:
            raise HTTPException(400, f"Invalid scope '{s}'. Must be one of: {', '.join(sorted(valid_scopes))}")

    raw_key = f"rsk_{secrets.token_urlsafe(32)}"
    key_hash = hashlib.sha256(raw_key.encode()).hexdigest()

    expires_at = None
    if data.expires_in_days:
        from datetime import timedelta
        expires_at = datetime.now(timezone.utc) + timedelta(days=data.expires_in_days)

    api_key = ApiKey(
        name=data.name,
        key_hash=key_hash,
        role=data.role,
        scopes=data.scopes,
        domain_ids=data.domain_ids,
        created_by=request.state.user.identity,
        expires_at=expires_at,
    )
    session.add(api_key)
    await session.commit()
    await session.refresh(api_key)

    return CreateKeyResponse(
        id=str(api_key.id),
        name=api_key.name,
        key=raw_key,
        role=api_key.role,
        scopes=api_key.scopes or [],
        domain_ids=api_key.domain_ids or [],
        created_at=api_key.created_at.isoformat(),
    )


@router.get("", dependencies=[Depends(require_action(Action.ADMIN))])
async def list_api_keys(
    session: AsyncSession = Depends(get_session),
) -> list[KeyInfo]:
    result = await session.execute(
        select(ApiKey).order_by(ApiKey.created_at.desc())
    )
    keys = result.scalars().all()
    return [
        KeyInfo(
            id=str(k.id),
            name=k.name,
            role=k.role,
            scopes=k.scopes or [],
            domain_ids=k.domain_ids or [],
            created_by=k.created_by,
            revoked=k.revoked,
            last_used_at=k.last_used_at.isoformat() if k.last_used_at else None,
            expires_at=k.expires_at.isoformat() if k.expires_at else None,
            created_at=k.created_at.isoformat(),
        )
        for k in keys
    ]


@router.delete("/{key_id}", dependencies=[Depends(require_action(Action.ADMIN))])
async def revoke_api_key(
    key_id: UUID,
    session: AsyncSession = Depends(get_session),
):
    result = await session.execute(select(ApiKey).where(ApiKey.id == key_id))
    api_key = result.scalar_one_or_none()
    if not api_key:
        raise HTTPException(404, "API key not found")
    api_key.revoked = True
    await session.commit()
    return {"status": "revoked", "id": str(key_id), "name": api_key.name}
