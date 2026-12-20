"""Make mcp_refresh_tokens.expires_at NOT NULL.

Revision ID: h2b4c6d8e012
Revises: g1a2b3c4d567
Create Date: 2026-12-20

Existing rows may have NULL expiry (issuance used to leave it unset).
Backfill them from created_at + 24h so the column can be made NOT NULL.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "h2b4c6d8e012"
down_revision: Union[str, None] = "g1a2b3c4d567"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_table(bind, table: str) -> bool:
    from sqlalchemy import inspect
    return table in inspect(bind).get_table_names()


def _column_is_nullable(bind, table: str, column: str) -> bool:
    from sqlalchemy import inspect
    for col in inspect(bind).get_columns(table):
        if col["name"] == column:
            return bool(col.get("nullable", True))
    return True


def upgrade() -> None:
    bind = op.get_bind()
    if not _has_table(bind, "mcp_refresh_tokens"):
        return

    if _column_is_nullable(bind, "mcp_refresh_tokens", "expires_at"):
        # Backfill rows whose expiry was never set: bound them to
        # created_at + 24h (the access-token window used by the issuer),
        # falling back to now + 24h when created_at is missing.
        if bind.dialect.name == "postgresql":
            backfill = (
                "UPDATE mcp_refresh_tokens "
                "SET expires_at = CAST(EXTRACT(EPOCH FROM COALESCE(created_at, now())) AS INT) + 86400 "
                "WHERE expires_at IS NULL"
            )
        else:
            backfill = (
                "UPDATE mcp_refresh_tokens "
                "SET expires_at = CAST(strftime('%s', COALESCE(created_at, 'now')) AS INT) + 86400 "
                "WHERE expires_at IS NULL"
            )
        bind.execute(sa.text(backfill))
        with op.batch_alter_table("mcp_refresh_tokens") as batch_op:
            batch_op.alter_column(
                "expires_at",
                existing_type=sa.Integer(),
                nullable=False,
            )


def downgrade() -> None:
    bind = op.get_bind()
    if not _has_table(bind, "mcp_refresh_tokens"):
        return

    if not _column_is_nullable(bind, "mcp_refresh_tokens", "expires_at"):
        with op.batch_alter_table("mcp_refresh_tokens") as batch_op:
            batch_op.alter_column(
                "expires_at",
                existing_type=sa.Integer(),
                nullable=True,
            )
