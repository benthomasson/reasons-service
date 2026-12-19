"""Central domain-scoped data access enforcement.

Domain isolation used to depend on every endpoint remembering to add
``Model.domain_id == domain_id`` to its queries and joins. A missed
predicate silently leaked rows across domains and nothing caught it.

This module makes domain scoping a runtime guarantee instead of a
convention:

* ``set_domain_scope()`` / ``domain_scope()`` record the active domain for
  the current request context (a ``contextvars.ContextVar``, so it is safe
  under concurrency and async handlers).
* A ``do_orm_execute`` event listener on the ``AsyncSession`` class
  automatically appends ``with_loader_criteria`` for every domain-scoped
  model whenever a scope is active. Handlers cannot forget the predicate —
  even a bare ``select(Source)`` is filtered to the active domain.
* ``check_domain_scoped_sql()`` guards hand-written ``text()`` SQL, which
  bypasses ORM events, by refusing statements that touch a domain-scoped
  table without a ``domain_id`` predicate.

Endpoints that legitimately need cross-domain access (domain listing,
audit-log browsing, task-by-id lookups, personas) simply never activate a
scope — enforcement only applies while a scope is active.
"""

from __future__ import annotations

import re
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Iterator
from uuid import UUID

from sqlalchemy import event
from sqlalchemy import text as _sa_text
from sqlalchemy.orm import Session, with_loader_criteria
from starlette.requests import Request  # noqa: F401  (type-only import)

__all__ = [
    "get_domain_scope",
    "set_domain_scope",
    "reset_domain_scope",
    "domain_scope",
    "unscoped",
    "require_domain_scope",
    "domain_scoped_models",
    "check_domain_scoped_sql",
    "scoped_text",
    "install_domain_scoping",
    "DomainScopeError",
]


class DomainScopeError(Exception):
    """Raised when a query would violate domain isolation."""


# --- Active scope (per-request, async-safe) ---------------------------------

_current_domain_scope: ContextVar[UUID | None] = ContextVar(
    "reasons_domain_scope", default=None
)


def get_domain_scope() -> UUID | None:
    """Return the domain id queries are currently scoped to, if any."""
    return _current_domain_scope.get()


def set_domain_scope(domain_id: UUID | str | None) -> None:
    """Activate domain scoping for the rest of the current context."""
    _current_domain_scope.set(UUID(str(domain_id)) if domain_id is not None else None)


def reset_domain_scope() -> None:
    """Deactivate domain scoping (e.g. after a request finishes)."""
    _current_domain_scope.set(None)


@contextmanager
def domain_scope(domain_id: UUID | str) -> Iterator[UUID]:
    """Temporarily activate domain scoping."""
    token = _current_domain_scope.set(UUID(str(domain_id)))
    try:
        yield UUID(str(domain_id))
    finally:
        _current_domain_scope.reset(token)


@contextmanager
def unscoped() -> Iterator[None]:
    """Temporarily disable domain scoping for explicitly cross-domain work."""
    token = _current_domain_scope.set(None)
    try:
        yield
    finally:
        _current_domain_scope.reset(token)


# --- FastAPI dependency ------------------------------------------------------


async def require_domain_scope(request: Request):
    """Router dependency: scope all ORM queries in this request to one domain.

    Reads ``domain_id`` from the request path (the routers that need
    isolation are mounted under ``/api/domains/{domain_id}``), activates the
    scope for the duration of the request, and clears it afterwards. Because
    scoping is applied by the ORM event listener below, every endpoint under
    the mount point — present and future — is isolated without each handler
    having to remember anything.

    Must be an async generator so the scope is set and reset in the same
    context the endpoint handler runs in.
    """
    from fastapi import HTTPException

    raw = request.path_params.get("domain_id")
    if not raw:
        # No domain in the path (e.g. collection endpoints) — nothing to scope.
        yield
        return
    try:
        domain_id = UUID(str(raw))
    except (ValueError, AttributeError, TypeError):
        raise HTTPException(status_code=404, detail="Domain not found")
    token = _current_domain_scope.set(domain_id)
    try:
        yield
    finally:
        _current_domain_scope.reset(token)


# --- Model registry ----------------------------------------------------------


def domain_scoped_models() -> list[type]:
    """All ORM classes carrying a ``domain_id`` column.

    ``Domain`` itself is excluded: it *identifies* domains rather than being
    scoped by one, and domain listing must stay cross-domain. Composite-key
    models (Entry, Summary, Nogood) have domain_id in the primary key but
    are still scoped by it, so they are included.
    """
    from reasons_service.db.models import Base, Domain

    models = []
    for mapper in list(Base.registry.mappers):
        cls = mapper.class_
        if cls is Domain:
            continue
        if "domain_id" in mapper.columns:
            models.append(cls)
    return sorted(models, key=lambda c: c.__tablename__)


# --- ORM enforcement ---------------------------------------------------------

_installed = False
_models_cache: list[type] | None = None


def _scoped_model_classes() -> list[type]:
    """Cached model list — recomputed only if new mappers get registered."""
    global _models_cache
    if _models_cache is None:
        _models_cache = domain_scoped_models()
    return _models_cache


def _criteria_for(model: type, scope: UUID):
    return with_loader_criteria(
        model, lambda cls: cls.domain_id == scope, include_aliases=True
    )


def _apply_domain_criteria(execute_state) -> None:
    """``do_orm_execute`` hook: inject domain criteria into ORM statements."""
    scope = _current_domain_scope.get()
    if scope is None:
        return

    if not (execute_state.is_select or execute_state.is_update or execute_state.is_delete):
        return

    # Only statements with ORM context carry loader criteria; plain Core
    # text() queries pass through (guarded separately by scoped_text).
    if not execute_state.is_orm_statement:
        return

    stmt = execute_state.statement
    for model in _scoped_model_classes():
        stmt = stmt.options(_criteria_for(model, scope))
    execute_state.statement = stmt


def install_domain_scoping() -> None:
    """Register the domain-scoping event listener (idempotent)."""
    global _installed
    if _installed:
        return
    from reasons_service.db.models import Base  # noqa: F401  (ensures registry)

    event.listen(Session, "do_orm_execute", _apply_domain_criteria)
    _installed = True


# --- Raw SQL guard ------------------------------------------------------------

# Tables whose rows belong to exactly one domain. Must match the tables that
# carry a domain_id column in reasons_service/db/models.py and schema.sql.
_DOMAIN_SCOPED_TABLES = frozenset(
    {
        "domain_members",
        "sources",
        "entries",
        "summaries",
        "nogoods",
        "assessments",
        "proposals",
        "source_chunks",
        "topics",
        "tasks",
        "chat_conversations",
        "embeddings",
        "rms_nodes",
        "rms_justifications",
        "rms_nogoods",
        "rms_propagation_log",
    }
)

_TABLE_RE = re.compile(r"\b(?:from|join)\s+([a-zA-Z_][a-zA-Z0-9_]*)", re.IGNORECASE)
_PLAIN_DOMAIN_PREDICATE_RE = re.compile(r"\bdomain_id\s*=\s*[?:\w]+", re.IGNORECASE)


def check_domain_scoped_sql(sql: str) -> None:
    """Reject raw SQL that touches a domain-scoped table unscoped.

    ORM queries are protected by the event listener above, but hand-written
    ``text()`` statements bypass it. Route them through this guard so a
    missing ``domain_id = :pid`` predicate fails loudly instead of leaking
    rows across domains.
    """
    if _current_domain_scope.get() is None:
        return
    tables = {m.group(1).lower() for m in _TABLE_RE.finditer(sql)}
    if not (tables & _DOMAIN_SCOPED_TABLES):
        return
    if _PLAIN_DOMAIN_PREDICATE_RE.search(sql):
        return
    raise DomainScopeError(
        "Refusing to run cross-domain SQL: statement touches "
        f"{sorted(tables & _DOMAIN_SCOPED_TABLES)} without a domain_id predicate"
    )


def scoped_text(sql: str):
    """``sqlalchemy.text()`` with the domain-scope guard applied."""
    check_domain_scoped_sql(sql)
    return _sa_text(sql)
