"""Add public column to projects table

Revision ID: 0001
Revises:
Create Date: 2026-05-18
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "0001"
down_revision: Union[str, None] = "0000"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_table(name):
    from sqlalchemy import inspect
    return name in inspect(op.get_bind()).get_table_names()


def upgrade() -> None:
    if _has_table("projects"):
        op.add_column("projects", sa.Column("public", sa.Boolean(), nullable=False, server_default="false"))


def downgrade() -> None:
    if _has_table("projects"):
        op.drop_column("projects", "public")
