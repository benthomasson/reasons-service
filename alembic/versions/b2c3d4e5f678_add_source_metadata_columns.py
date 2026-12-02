"""add_source_metadata_columns

Revision ID: b2c3d4e5f678
Revises: a1b2c3d4e5f6
Create Date: 2026-09-21
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'b2c3d4e5f678'
down_revision: Union[str, None] = 'a1b2c3d4e5f6'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_column(table, column):
    from sqlalchemy import inspect
    return column in [c["name"] for c in inspect(op.get_bind()).get_columns(table)]


def upgrade() -> None:
    for col_name, col_type in [
        ('title', sa.String()), ('description', sa.Text()), ('author', sa.String()),
        ('content_type', sa.String()), ('added_by', sa.String()), ('license', sa.String()),
    ]:
        if not _has_column('sources', col_name):
            op.add_column('sources', sa.Column(col_name, col_type, nullable=True))


def downgrade() -> None:
    op.drop_column('sources', 'license')
    op.drop_column('sources', 'added_by')
    op.drop_column('sources', 'content_type')
    op.drop_column('sources', 'author')
    op.drop_column('sources', 'description')
    op.drop_column('sources', 'title')
