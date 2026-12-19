"""Drop dead schema: claims and pipeline_runs tables.

Revision ID: h2b4c6d8e789
Revises: g1a2b3c4d567
Create Date: 2026-12-19

Neither table is read from or written to by any code. Beliefs live in the
RMS tables (rms_nodes et al., managed via reasons_service/rms/api.py) and
graph execution tracking was never implemented — the tasks table handles
background job tracking. The claims table (and its review_status column)
predates the RMS and was never wired up; keeping it risks it being mistaken
for the belief entry point.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "h2b4c6d8e789"
down_revision: Union[str, None] = "g1a2b3c4d567"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _has_table(name):
    from sqlalchemy import inspect
    return name in inspect(op.get_bind()).get_table_names()


def upgrade() -> None:
    # Dropping a table drops its indexes with it.
    if _has_table("pipeline_runs"):
        op.drop_table("pipeline_runs")

    if _has_table("claims"):
        op.drop_table("claims")


def downgrade() -> None:
    if not _has_table("pipeline_runs"):
        op.create_table(
            "pipeline_runs",
            sa.Column("id", sa.Uuid(as_uuid=True), primary_key=True, server_default=sa.text("gen_random_uuid()")),
            sa.Column("domain_id", sa.Uuid(as_uuid=True), sa.ForeignKey("domains.id", ondelete="CASCADE"), nullable=False),
            sa.Column("graph_name", sa.String, nullable=False),
            sa.Column("thread_id", sa.String, nullable=False),
            sa.Column("status", sa.String, server_default="running"),
            sa.Column("progress", sa.JSON, server_default="{}"),
            sa.Column("started_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
            sa.Column("completed_at", sa.DateTime(timezone=True)),
            sa.Column("error", sa.Text),
        )
        op.create_index("idx_pipeline_domain", "pipeline_runs", ["domain_id"])

    if not _has_table("claims"):
        op.create_table(
            "claims",
            sa.Column("id", sa.String, primary_key=True),
            sa.Column("domain_id", sa.Uuid(as_uuid=True), sa.ForeignKey("domains.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("text", sa.Text, nullable=False),
            sa.Column("status", sa.String, server_default="IN"),
            sa.Column("source", sa.Text),
            sa.Column("source_hash", sa.Text),
            sa.Column("review_status", sa.String, server_default="pending"),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        )
        op.create_index("idx_claims_domain", "claims", ["domain_id"])
        op.create_index("idx_claims_status", "claims", ["domain_id", "status"])

        bind = op.get_bind()
        if bind.dialect.name == "postgresql":
            bind.execute(sa.text(
                "CREATE INDEX IF NOT EXISTS idx_claims_fts ON claims "
                "USING gin(to_tsvector('english', text))"
            ))
