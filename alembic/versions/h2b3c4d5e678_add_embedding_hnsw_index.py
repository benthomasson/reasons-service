"""Add HNSW index on embeddings.embedding for indexed vector search.

Revision ID: h2b3c4d5e678
Revises: g1a2b3c4d567
Create Date: 2026-12-08

The vector-search query path orders by `embedding <=> CAST(:qv AS vector)`
(cosine distance). Without an HNSW index every query degrades to a full
sequential scan of the embeddings table. This migration adds the index so
pgvector can serve queries without scanning all rows.

No-op on non-PostgreSQL backends and on PostgreSQL databases where the
vector extension is not enabled (the embeddings table does not exist there).
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "h2b3c4d5e678"
down_revision: Union[str, None] = "g1a2b3c4d567"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _pgvector_enabled(bind) -> bool:
    """Check if the vector extension is already enabled in this database."""
    result = bind.execute(
        sa.text("SELECT 1 FROM pg_extension WHERE extname = 'vector'")
    )
    return result.scalar() is not None


def _has_table(bind, name: str) -> bool:
    from sqlalchemy import inspect
    return name in inspect(bind).get_table_names()


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    if not _pgvector_enabled(bind):
        return
    if not _has_table(bind, "embeddings"):
        # Table was skipped when pgvector was not enabled at baseline time.
        return

    bind.execute(sa.text(
        "CREATE INDEX IF NOT EXISTS idx_embeddings_hnsw ON embeddings "
        "USING hnsw(embedding vector_cosine_ops)"
    ))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    if not _has_table(bind, "embeddings"):
        return

    bind.execute(sa.text("DROP INDEX IF EXISTS idx_embeddings_hnsw"))
