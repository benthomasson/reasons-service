"""Add api_keys table for scoped programmatic access.

Revision ID: g1a2b3c4d567
Revises: f8a9b0c1d234
Create Date: 2026-12-01
"""

from alembic import op
import sqlalchemy as sa

revision = "g1a2b3c4d567"
down_revision = "f8a9b0c1d234"
branch_labels = None
depends_on = None


def upgrade() -> None:
    bind = op.get_bind()
    exists = bind.execute(
        sa.text("SELECT 1 FROM information_schema.tables WHERE table_name = 'api_keys'")
    ).fetchone()
    if exists:
        return

    op.create_table(
        "api_keys",
        sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
        sa.Column("name", sa.String, nullable=False),
        sa.Column("key_hash", sa.String, nullable=False, unique=True),
        sa.Column("role", sa.String, nullable=False, server_default="editor"),
        sa.Column("scopes", sa.JSON, server_default="[]"),
        sa.Column("domain_ids", sa.JSON, server_default="[]"),
        sa.Column("created_by", sa.String, nullable=False),
        sa.Column("revoked", sa.Boolean, nullable=False, server_default="false"),
        sa.Column("last_used_at", sa.DateTime(timezone=True)),
        sa.Column("expires_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.text("now()")),
    )


def downgrade() -> None:
    op.drop_table("api_keys")
