"""Add mcp_pending_auth and mcp_auth_codes tables for worker-independent OAuth state.

Revision ID: h2b3c4d5e678
Revises: g1a2b3c4d567
Create Date: 2026-12-20
"""

from alembic import op
import sqlalchemy as sa

revision = "h2b3c4d5e678"
down_revision = "g1a2b3c4d567"
branch_labels = None
depends_on = None


def upgrade() -> None:
    from sqlalchemy import inspect
    tables = inspect(op.get_bind()).get_table_names()

    if "mcp_pending_auth" not in tables:
        op.create_table(
            "mcp_pending_auth",
            sa.Column("state", sa.String, primary_key=True),
            sa.Column("params_json", sa.JSON, nullable=False),
            sa.Column("client_id", sa.String, nullable=False),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        )

    if "mcp_auth_codes" not in tables:
        op.create_table(
            "mcp_auth_codes",
            sa.Column("code", sa.String, primary_key=True),
            sa.Column("code_data", sa.JSON, nullable=False),
            sa.Column("client_id", sa.String, nullable=False),
            sa.Column("expires_at", sa.Integer),
            sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
        )
        op.create_index("ix_mcp_auth_codes_expires_at", "mcp_auth_codes", ["expires_at"])


def downgrade() -> None:
    from sqlalchemy import inspect
    tables = inspect(op.get_bind()).get_table_names()

    if "mcp_auth_codes" in tables:
        op.drop_index("ix_mcp_auth_codes_expires_at", table_name="mcp_auth_codes")
        op.drop_table("mcp_auth_codes")
    if "mcp_pending_auth" in tables:
        op.drop_table("mcp_pending_auth")
