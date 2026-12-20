"""Hash MCP access token primary keys and store expiry as timestamptz.

The raw bearer token is no longer persisted: rows are keyed by the
SHA-256 digest of the token, and expires_at becomes a timezone-aware
datetime instead of an integer Unix timestamp.

Existing rows are dropped: their primary keys hold plaintext tokens that
can never match a SHA-256 lookup, and retaining them would keep the
plaintext material in the database. Affected clients simply re-authenticate.

Revision ID: h8b4c6d2e9f1
Revises: g1a2b3c4d567
Create Date: 2026-12-20
"""

from alembic import op
import sqlalchemy as sa

revision = "h8b4c6d2e9f1"
down_revision = "g1a2b3c4d567"
branch_labels = None
depends_on = None


def upgrade() -> None:
    from sqlalchemy import inspect
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    if "mcp_access_tokens" not in inspect(bind).get_table_names():
        return

    # Plaintext tokens cannot be migrated to digests (one-way hash).
    bind.execute(sa.text("DELETE FROM mcp_access_tokens"))
    bind.execute(sa.text("ALTER TABLE mcp_access_tokens RENAME COLUMN token TO token_hash"))
    bind.execute(sa.text("ALTER TABLE mcp_access_tokens ALTER COLUMN expires_at TYPE TIMESTAMPTZ "
                         "USING to_timestamp(expires_at)"))


def downgrade() -> None:
    from sqlalchemy import inspect
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    if "mcp_access_tokens" not in inspect(bind).get_table_names():
        return

    bind.execute(sa.text("ALTER TABLE mcp_access_tokens ALTER COLUMN expires_at TYPE BIGINT "
                         "USING extract(epoch from expires_at)::bigint"))
    bind.execute(sa.text("ALTER TABLE mcp_access_tokens RENAME COLUMN token_hash TO token"))
