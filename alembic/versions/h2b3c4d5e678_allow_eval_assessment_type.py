"""Allow 'eval' assessment_type for persisted eval results.

Revision ID: h2b3c4d5e678
Revises: g1a2b3c4d567
Create Date: 2026-12-19
"""

from typing import Sequence, Union

from alembic import op

revision: str = "h2b3c4d5e678"
down_revision: Union[str, None] = "g1a2b3c4d567"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.execute("ALTER TABLE assessments DROP CONSTRAINT IF EXISTS assessments_assessment_type_check")
    op.execute(
        "ALTER TABLE assessments ADD CONSTRAINT assessments_assessment_type_check "
        "CHECK (assessment_type IN ('exam', 'coverage', 'eval'))"
    )


def downgrade() -> None:
    bind = op.get_bind()
    if bind.dialect.name != "postgresql":
        return
    op.execute(
        "DELETE FROM assessments WHERE assessment_type = 'eval'"
    )
    op.execute("ALTER TABLE assessments DROP CONSTRAINT IF EXISTS assessments_assessment_type_check")
    op.execute(
        "ALTER TABLE assessments ADD CONSTRAINT assessments_assessment_type_check "
        "CHECK (assessment_type IN ('exam', 'coverage'))"
    )
