"""rename_projects_to_domains

Revision ID: c4d2b6f8a123
Revises: b3c1a5e7f912
Create Date: 2026-07-20 12:00:00.000000
"""
from typing import Sequence, Union

from alembic import op

revision: str = 'c4d2b6f8a123'
down_revision: Union[str, None] = 'b3c1a5e7f912'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None

# All tables that have a project_id FK column
_FK_TABLES = [
    "sources",
    "entries",
    "claims",
    "nogoods",
    "assessments",
    "pipeline_runs",
    "embeddings",
    "rms_nodes",
    "rms_justifications",
    "rms_nogoods",
    "rms_propagation_log",
    "rms_network_meta",
    "source_chunks",
    "topics",
]


def _has_table(name):
    from sqlalchemy import inspect
    return name in inspect(op.get_bind()).get_table_names()


def _has_column(table, column):
    from sqlalchemy import inspect
    cols = [c["name"] for c in inspect(op.get_bind()).get_columns(table)]
    return column in cols


def upgrade() -> None:
    if not _has_table("projects"):
        return
    op.rename_table("projects", "domains")
    if _has_column("domains", "domain"):
        op.alter_column("domains", "domain", new_column_name="description")
    for table in _FK_TABLES:
        if _has_table(table) and _has_column(table, "project_id"):
            op.alter_column(table, "project_id", new_column_name="domain_id")
    if _has_table("entry_sources") and _has_column("entry_sources", "entry_project_id"):
        op.alter_column("entry_sources", "entry_project_id", new_column_name="entry_domain_id")


def downgrade() -> None:
    if not _has_table("domains"):
        return
    if _has_table("entry_sources") and _has_column("entry_sources", "entry_domain_id"):
        op.alter_column("entry_sources", "entry_domain_id", new_column_name="entry_project_id")
    for table in reversed(_FK_TABLES):
        if _has_table(table) and _has_column(table, "domain_id"):
            op.alter_column(table, "domain_id", new_column_name="project_id")
    if _has_column("domains", "description"):
        op.alter_column("domains", "description", new_column_name="domain")
    op.rename_table("domains", "projects")
