"""Add mcp_authorization_codes table for shared OAuth code storage.

Authorization codes were previously held in an in-process dictionary on the
ReasonsOAuthProvider instance, which meant a code issued by the worker that
handled the Google OAuth callback could not be exchanged by another worker
process. Persisting them to the database makes the authorization code flow
work across workers.

Revision ID: h2b3c4d5e678
Revises: g1a2b3c4d567
Create Date: 2026-12-19
"""

from alembic import op
import sqlalchemy as sa

revision = "h2b3c4d5e678"
down_revision = "g1a2b3c4d567"
branch_labels = None
depends_on = None


def upgrade() -> None:
    from sqlalchemy import inspect
    if "mcp_authorization_codes" in inspect(op.get_bind()).get_table_names():
        return

    op.create_table(
        "mcp_authorization_codes",
        sa.Column("code", sa.String, primary_key=True),
        sa.Column("client_id", sa.String, nullable=False),
        sa.Column("scopes", sa.JSON, server_default="[]"),
        sa.Column("expires_at", sa.Integer),
        sa.Column("code_challenge", sa.String, nullable=False),
        sa.Column("redirect_uri", sa.String, nullable=False),
        sa.Column("redirect_uri_provided_explicitly", sa.Boolean, nullable=False, server_default="false"),
        sa.Column("resource", sa.String),
        sa.Column("subject", sa.String),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )


def downgrade() -> None:
    op.drop_table("mcp_authorization_codes")
