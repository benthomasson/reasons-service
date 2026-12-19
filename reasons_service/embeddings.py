"""Embedding generation and storage using fastembed.

PostgreSQL: stores vectors via pgvector and searches with the `<=>`
cosine-distance operator.  SQLite: stores vectors as packed float32
BLOBs in the same table and computes cosine similarity in Python, so
semantic search is available on both backends.
"""

import json
import math
import struct
from pathlib import Path
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy import text as sa_text

from reasons_service.config import settings
from reasons_service.db.connection import get_sync_session
from reasons_service.db.models import Embedding, Entry, Source
from reasons_service.rms import api as rms_api

EMBED_MODEL = "BAAI/bge-small-en-v1.5"
EMBED_DIM = 384

# Lazy-loaded model singleton
_model = None


def _get_model():
    from fastembed import TextEmbedding
    global _model
    if _model is None:
        _model = TextEmbedding(EMBED_MODEL)
    return _model


def _pack_vector(vector: list[float]) -> bytes:
    """Serialize a float32 vector into a BLOB for SQLite storage."""
    return struct.pack(f"<{len(vector)}f", *vector)


def _unpack_vector(blob: bytes) -> list[float]:
    """Deserialize a packed BLOB back into a list of floats."""
    n = len(blob) // 4
    return list(struct.unpack(f"<{n}f", blob))


def _cosine_similarity(a: list[float], b: list[float]) -> float:
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(x * x for x in b))
    if not na or not nb:
        return 0.0
    return sum(x * y for x, y in zip(a, b)) / (na * nb)


def _ensure_sqlite_embeddings_table(session) -> None:
    """Create the embeddings table on SQLite (no pgvector required)."""
    session.execute(sa_text(
        "CREATE TABLE IF NOT EXISTS embeddings ("
        "  id INTEGER PRIMARY KEY AUTOINCREMENT,"
        "  domain_id TEXT NOT NULL,"
        "  source_table TEXT NOT NULL,"
        "  source_id TEXT NOT NULL,"
        "  label TEXT,"
        "  embedding BLOB NOT NULL,"
        "  created_at DATETIME DEFAULT CURRENT_TIMESTAMP"
        ")"
    ))
    session.execute(sa_text(
        "CREATE INDEX IF NOT EXISTS idx_embeddings_domain ON embeddings(domain_id)"
    ))


def build_embeddings(domain_id: UUID) -> dict[str, int]:
    """Build embeddings for all entries, beliefs, and sources in a domain.

    Works on both PostgreSQL (pgvector) and SQLite (packed BLOBs).
    """
    if Embedding is None and settings.db_backend != "sqlite":
        return {"entries": 0, "beliefs": 0, "sources": 0}

    model = _get_model()
    is_sqlite = settings.db_backend == "sqlite"

    with get_sync_session() as session:
        if is_sqlite:
            _ensure_sqlite_embeddings_table(session)
            session.execute(
                sa_text("DELETE FROM embeddings WHERE domain_id = :pid"),
                {"pid": domain_id.hex},
            )
        else:
            session.execute(
                delete(Embedding).where(Embedding.domain_id == domain_id)
            )

        items = []

        entries = session.execute(
            select(Entry.id, Entry.title, Entry.content)
            .where(Entry.domain_id == domain_id)
        ).all()
        for e in entries:
            text = f"{e.title}. {e.content}" if e.title else e.content
            items.append(("entries", str(e.id), e.title or e.id, text))

        beliefs = _load_belief_texts(domain_id)
        for node_id, node_text in beliefs:
            items.append(("beliefs", node_id, node_text[:80], node_text))

        sources = session.execute(
            select(Source.slug, Source.content)
            .where(Source.domain_id == domain_id)
        ).all()
        for s in sources:
            text = f"{s.slug}. {s.content[:2000]}"
            items.append(("sources", s.slug, s.slug, text))

        if not items:
            session.commit()
            return {"entries": 0, "beliefs": 0, "sources": 0}

        texts = [item[3] for item in items]
        vectors = list(model.embed(texts))

        if is_sqlite:
            for (source_table, source_id, label, _text), vector in zip(items, vectors):
                session.execute(
                    sa_text(
                        "INSERT INTO embeddings "
                        "(domain_id, source_table, source_id, label, embedding) "
                        "VALUES (:pid, :source_table, :source_id, :label, :embedding)"
                    ),
                    {
                        "pid": domain_id.hex,
                        "source_table": source_table,
                        "source_id": source_id,
                        "label": label,
                        "embedding": _pack_vector(vector.tolist()),
                    },
                )
        else:
            for (source_table, source_id, label, _text), vector in zip(items, vectors):
                session.add(Embedding(
                    domain_id=domain_id,
                    source_table=source_table,
                    source_id=source_id,
                    label=label,
                    embedding=vector.tolist(),
                ))

        session.commit()

    counts = {"entries": len(entries), "beliefs": len(beliefs), "sources": len(sources)}
    return counts


def _load_belief_texts(domain_id: UUID) -> list[tuple[str, str]]:
    """Load (id, text) for all belief nodes in a domain, on either backend.

    PostgreSQL reads rms_nodes directly.  SQLite reads the per-domain
    reasons.db file (rms_nodes does not exist on SQLite).
    """
    if settings.db_backend == "sqlite":
        import sqlite3
        db = rms_api._db_path(domain_id)
        if not Path(db).exists():
            return []
        conn = sqlite3.connect(db)
        try:
            return conn.execute("SELECT id, text FROM nodes").fetchall()
        except sqlite3.OperationalError:
            return []
        finally:
            conn.close()
    with get_sync_session() as session:
        return [
            (r.id, r.text)
            for r in session.execute(
                sa_text("SELECT id, text FROM rms_nodes WHERE domain_id = :pid"),
                {"pid": str(domain_id)},
            ).all()
        ]


def embed_query(query: str) -> list[float]:
    """Embed a single query string. Returns vector as list of floats."""
    model = _get_model()
    vectors = list(model.embed([query]))
    return vectors[0].tolist()


def semantic_search(domain_id: UUID, query: str, limit: int = 5) -> list[dict]:
    """Vector similarity search over a domain's embeddings.

    Works on both PostgreSQL (pgvector cosine distance) and SQLite
    (packed BLOBs scored with cosine similarity in Python).

    Returns a list of dicts with source_table, source_id, label and
    score (cosine similarity, higher is better), best match first.
    """
    if Embedding is None and settings.db_backend != "sqlite":
        return []

    qvec = embed_query(query)

    if settings.db_backend == "sqlite":
        with get_sync_session() as session:
            _ensure_sqlite_embeddings_table(session)
            rows = session.execute(
                sa_text(
                    "SELECT source_table, source_id, label, embedding "
                    "FROM embeddings WHERE domain_id = :pid"
                ),
                {"pid": domain_id.hex},
            ).all()
        scored = [
            {
                "source_table": r[0],
                "source_id": r[1],
                "label": r[2],
                "score": _cosine_similarity(qvec, _unpack_vector(r[3])),
            }
            for r in rows
        ]
        scored.sort(key=lambda r: r["score"], reverse=True)
        return scored[:limit]

    with get_sync_session() as session:
        rows = session.execute(
            sa_text(
                "SELECT source_table, source_id, label, "
                "1 - (embedding <=> :qv) AS score "
                "FROM embeddings "
                "WHERE domain_id = :pid "
                "ORDER BY embedding <=> :qv "
                "LIMIT :lim"
            ),
            {"pid": str(domain_id), "qv": json.dumps(qvec), "lim": limit},
        ).all()
    return [
        {"source_table": r[0], "source_id": r[1], "label": r[2], "score": r[3]}
        for r in rows
    ]
