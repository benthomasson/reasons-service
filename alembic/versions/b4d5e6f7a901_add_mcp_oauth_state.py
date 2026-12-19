"""add_mcp_oauth_state

Shared OAuth state (pending Google authorizations and MCP authorization
codes) so /oauth/callback works across workers/replicas.

Revision ID: b4d5e6f7a901
Revises: g1a2b3c4d567
Create Date: 2026-12-19
"""
from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = "b4d5e6f7a901"
down_revision: Union[str, None] = "g1a2b3c4d567"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_table(name: str) -> bool:
    from sqlalchemy import inspect
    return name in inspect(op.get_bind()).get_table_names()


def _json_type():
    bind = op.get_bind()
    if bind.dialect.name == "postgresql":
        from sqlalchemy.dialects.postgresql import JSONB
        return JSONB()
    return sa.JSON()


def upgrade() -> None:
    if _has_table("mcp_oauth_state"):
        return
    op.create_table(
        "mcp_oauth_state",
        sa.Column("kind", sa.String(), nullable=False),
        sa.Column("key", sa.String(), nullable=False),
        sa.Column("data", _json_type(), nullable=False),
        sa.Column("expires_at", sa.Integer(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("kind", "key"),
    )


def downgrade() -> None:
    if _has_table("mcp_oauth_state"):
        op.drop_table("mcp_oauth_state")
