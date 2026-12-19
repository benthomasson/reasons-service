"""Add mcp_pending_auth table for cross-worker OAuth state.

Revision ID: h8b4c6d2e913
Revises: g1a2b3c4d567
Create Date: 2026-12-19
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision: str = "h8b4c6d2e913"
down_revision: Union[str, None] = "g1a2b3c4d567"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    from sqlalchemy import inspect

    if "mcp_pending_auth" in inspect(op.get_bind()).get_table_names():
        return

    op.create_table(
        "mcp_pending_auth",
        sa.Column("state", sa.String(), primary_key=True),
        sa.Column("client_id", sa.String(), nullable=False),
        sa.Column("params", JSONB(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
    )


def downgrade() -> None:
    op.drop_table("mcp_pending_auth")
