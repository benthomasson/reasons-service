"""Tests for schema hygiene — no dead tables in schema.sql or migrations.

The `claims` table (with its review_status column) and the `pipeline_runs`
table were dead schema: no code read from or wrote to them. Beliefs live in
the RMS tables (rms_nodes et al., managed via reasons_service/rms/api.py) and
background job tracking uses the tasks table. These tests keep them from
creeping back in.
"""

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCHEMA_SQL = REPO_ROOT / "reasons_service" / "db" / "schema.sql"
MIGRATIONS_DIR = REPO_ROOT / "alembic" / "versions"

DEAD_TABLES = ("claims", "pipeline_runs")
DEAD_INDEXES = (
    "idx_claims_fts",
    "idx_claims_domain",
    "idx_claims_status",
    "idx_pipeline_domain",
)


def _schema_text() -> str:
    assert SCHEMA_SQL.exists(), f"missing schema file: {SCHEMA_SQL}"
    return SCHEMA_SQL.read_text()


class TestSchemaHasNoDeadTables:
    @pytest.mark.parametrize("table", DEAD_TABLES)
    def test_dead_table_absent_from_schema_sql(self, table):
        schema = _schema_text()
        assert f"CREATE TABLE IF NOT EXISTS {table} (" not in schema, (
            f"`{table}` is dead schema — no code reads or writes it. "
            "Beliefs are stored in rms_nodes; background jobs use tasks."
        )

    @pytest.mark.parametrize("index", DEAD_INDEXES)
    def test_dead_index_absent_from_schema_sql(self, index):
        schema = _schema_text()
        assert f"CREATE INDEX IF NOT EXISTS {index} " not in schema

    def test_review_status_column_gone(self):
        assert "review_status" not in _schema_text()

    def test_belief_store_is_rms_nodes(self):
        """rms_nodes (not a claims table) is the authoritative belief store."""
        assert "CREATE TABLE IF NOT EXISTS rms_nodes (" in _schema_text()
        assert "CREATE INDEX IF NOT EXISTS idx_rms_nodes_fts ON rms_nodes" in _schema_text()


class TestDropDeadSchemaMigration:
    """Existing deployments still have the dead tables — a migration must drop them."""

    MIGRATION = MIGRATIONS_DIR / "h2b4c6d8e789_drop_dead_schema.py"

    def test_migration_exists(self):
        assert self.MIGRATION.exists()

    def test_migration_drops_both_tables(self):
        src = self.MIGRATION.read_text()
        assert 'drop_table("pipeline_runs")' in src
        assert 'drop_table("claims")' in src

    def test_migration_guarded_by_table_checks(self):
        """Must not fail on databases that never had (or already dropped) the tables."""
        src = self.MIGRATION.read_text()
        assert src.count('_has_table("pipeline_runs")') >= 2
        assert src.count('_has_table("claims")') >= 2

    def test_migration_chains_from_api_keys_head(self):
        src = self.MIGRATION.read_text()
        assert 'down_revision' in src
        assert "g1a2b3c4d567" in src, "must chain from the previous head (api_keys)"

    def test_migration_is_only_file_creating_dead_tables(self):
        """No other migration may (re)create the dead tables."""
        import re

        pattern = re.compile(
            r"create_table\s*\(\s*[\"'](?:claims|pipeline_runs)[\"']"
        )
        for path in MIGRATIONS_DIR.glob("*.py"):
            if path.name == self.MIGRATION.name:
                continue  # its downgrade() legitimately recreates them
            assert not pattern.search(path.read_text()), (
                f"{path.name} creates a dead table (claims/pipeline_runs)"
            )


class TestModelsMatchLiveSchema:
    def test_no_claim_or_pipeline_run_models(self):
        """SQLAlchemy metadata is what init_db() creates on SQLite — it must not
        resurrect the dead tables."""
        import os

        os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite://")
        os.environ.setdefault("DATABASE_URL_SYNC", "sqlite://")

        from reasons_service.db.models import Base

        table_names = set(Base.metadata.tables)
        for table in DEAD_TABLES:
            assert table not in table_names
        # The authoritative belief store must be present.
        assert "nogoods" in table_names
