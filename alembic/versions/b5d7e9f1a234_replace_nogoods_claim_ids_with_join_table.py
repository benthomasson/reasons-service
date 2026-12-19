"""Replace nogoods.claim_ids JSONB with a foreign-key join table.

Revision ID: b5d7e9f1a234
Revises: g1a2b3c4d567
Create Date: 2026-12-19

Issue #29 (nogoods-use-json-not-fk-for-claims): `nogoods.claim_ids` stored
related claim IDs as a JSONB array, trading referential integrity for the
convenience of avoiding a composite-FK join table. This migration introduces
the `nogood_claims` join table with composite foreign keys to
`nogoods(id, domain_id)` and `claims(id, domain_id)`, backfills it from the
existing JSONB data, and drops the `claim_ids` column.
"""
from alembic import op
import sqlalchemy as sa

revision = "b5d7e9f1a234"
down_revision = "g1a2b3c4d567"
branch_labels = None
depends_on = None


def upgrade() -> None:
    from sqlalchemy import inspect
    bind = op.get_bind()

    # The claims table is created by schema.sql; create it here too so the
    # composite foreign key has a target even on databases provisioned only
    # through alembic (e.g. 0000_baseline, which uses create_all on models).
    if "claims" not in inspect(bind).get_table_names():
        op.create_table(
            "claims",
            sa.Column("id", sa.String, primary_key=True),
            sa.Column("domain_id", sa.Uuid(as_uuid=True),
                      sa.ForeignKey("domains.id", ondelete="CASCADE"), primary_key=True),
            sa.Column("text", sa.String, nullable=False),
            sa.Column("status", sa.String, server_default="IN"),
            sa.Column("source", sa.String),
            sa.Column("source_hash", sa.String),
            sa.Column("review_status", sa.String, server_default="pending"),
            sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
            sa.Column("updated_at", sa.DateTime(timezone=True), server_default=sa.text("now()")),
        )

    op.create_table(
        "nogood_claims",
        sa.Column("nogood_id", sa.String, primary_key=True),
        sa.Column("domain_id", sa.Uuid(as_uuid=True), primary_key=True),
        sa.Column("claim_id", sa.String, primary_key=True),
        sa.ForeignKeyConstraint(
            ["nogood_id", "domain_id"],
            ["nogoods.id", "nogoods.domain_id"],
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["claim_id", "domain_id"],
            ["claims.id", "claims.domain_id"],
            ondelete="CASCADE",
        ),
    )

    op.create_index(
        "idx_nogood_claims_nogood", "nogood_claims", ["nogood_id", "domain_id"]
    )
    op.create_index(
        "idx_nogood_claims_claim", "nogood_claims", ["claim_id", "domain_id"]
    )

    # Backfill join rows from the old JSONB array, keeping only claim IDs
    # that still exist in claims (drops dangling references).
    if bind.dialect.name == "postgresql":
        bind.execute(sa.text("""
            INSERT INTO nogood_claims (nogood_id, domain_id, claim_id)
            SELECT n.id, n.domain_id, claim_id
            FROM nogoods n
            CROSS JOIN LATERAL jsonb_array_elements_text(n.claim_ids) AS claim_id
            JOIN claims c ON c.id = claim_id AND c.domain_id = n.domain_id
            ON CONFLICT DO NOTHING
        """))

    with op.batch_alter_table("nogoods") as batch:
        batch.drop_column("claim_ids")


def downgrade() -> None:
    bind = op.get_bind()

    with op.batch_alter_table("nogoods") as batch:
        batch.add_column(sa.Column("claim_ids", sa.JSON))

    if bind.dialect.name == "postgresql":
        bind.execute(sa.text("""
            UPDATE nogoods n
            SET claim_ids = COALESCE(
                (SELECT jsonb_agg(nc.claim_id ORDER BY nc.claim_id)
                 FROM nogood_claims nc
                 WHERE nc.nogood_id = n.id AND nc.domain_id = n.domain_id),
                '[]'::jsonb)
        """))

    op.drop_index("idx_nogood_claims_nogood", table_name="nogood_claims")
    op.drop_index("idx_nogood_claims_claim", table_name="nogood_claims")
    op.drop_table("nogood_claims")
