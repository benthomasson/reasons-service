"""Add HNSW vector index on embeddings.embedding.

Revision ID: h2b3c4d5e678
Revises: g1a2b3c4d567
Create Date: 2026-12-19

Enables indexed nearest-neighbor search over the pgvector column
(384-dim fastembed vectors) instead of a sequential scan per query.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "h2b3c4d5e678"
down_revision: Union[str, None] = "g1a2b3c4d567"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

INDEX_NAME = "idx_embeddings_embedding"
CREATE_INDEX_SQL = (
    f"CREATE INDEX IF NOT EXISTS {INDEX_NAME} ON embeddings "
    "USING hnsw (embedding vector_cosine_ops)"
)
DROP_INDEX_SQL = f"DROP INDEX IF EXISTS {INDEX_NAME}"


def _pgvector_enabled(bind) -> bool:
    """Check if the vector extension is enabled in this database."""
    result = bind.execute(
        sa.text("SELECT 1 FROM pg_extension WHERE extname = 'vector'")
    )
    return result.scalar() is not None


def _embeddings_table_exists(bind) -> bool:
    from sqlalchemy import inspect

    return "embeddings" in inspect(bind).get_table_names()


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    # embeddings table is skipped when pgvector is unavailable (see 0000_baseline)
    if not _pgvector_enabled(bind) or not _embeddings_table_exists(bind):
        return
    bind.execute(sa.text(CREATE_INDEX_SQL))


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    if not _pgvector_enabled(bind) or not _embeddings_table_exists(bind):
        return
    bind.execute(sa.text(DROP_INDEX_SQL))
