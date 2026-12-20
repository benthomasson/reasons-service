"""hash_mcp_tokens

Revision ID: h1a2b3c4d567
Revises: g1a2b3c4d567
Create Date: 2026-12-20

MCP access/refresh tokens are stored as SHA-256 digests instead of
plaintext. Renames mcp_access_tokens.token / mcp_refresh_tokens.token to
token_hash and re-hashes any plaintext values already persisted so
existing sessions keep working.
"""
from typing import Sequence, Union

from alembic import op

revision: str = "h1a2b3c4d567"
down_revision: Union[str, None] = "g1a2b3c4d567"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

_TABLES = ("mcp_access_tokens", "mcp_refresh_tokens")


def _has_table(name):
    from sqlalchemy import inspect
    return name in inspect(op.get_bind()).get_table_names()


def _has_column(table, column):
    from sqlalchemy import inspect
    cols = [c["name"] for c in inspect(op.get_bind()).get_columns(table)]
    return column in cols


def _rehash_existing(table):
    """Hash plaintext token values written before this migration.

    Digests are exactly 64 hex chars; issued tokens are 43-char urlsafe
    strings, so length identifies rows that still hold plaintext.
    """
    import hashlib
    from sqlalchemy import text

    bind = op.get_bind()
    for (value,) in bind.execute(text(f"SELECT token_hash FROM {table}")).fetchall():
        if isinstance(value, str) and len(value) != 64:
            bind.execute(
                text(f"UPDATE {table} SET token_hash = :hashed WHERE token_hash = :old"),
                {"hashed": hashlib.sha256(value.encode()).hexdigest(), "old": value},
            )


def upgrade() -> None:
    for table in _TABLES:
        if not _has_table(table):
            continue
        if _has_column(table, "token_hash"):
            # Fresh schema already created the hashed column.
            continue
        op.alter_column(table, "token", new_column_name="token_hash")
        _rehash_existing(table)


def downgrade() -> None:
    # Downgrade cannot restore plaintext tokens (hashing is one-way);
    # it only restores the original column name.
    for table in _TABLES:
        if _has_table(table) and _has_column(table, "token_hash"):
            op.alter_column(table, "token_hash", new_column_name="token")
