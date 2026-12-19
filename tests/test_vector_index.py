"""Tests for the pgvector index on embeddings.embedding (issue #132).

Postgres/pgvector is not available in the test environment, so these tests
verify the schema sources directly: schema.sql (fresh databases via
docker-entrypoint-initdb.d) and the Alembic migration chain (existing
deployments). CLAUDE.md requires both to stay in sync.
"""

import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_SQL = REPO_ROOT / "reasons_service" / "db" / "schema.sql"
VERSIONS_DIR = REPO_ROOT / "alembic" / "versions"

VECTOR_INDEX_RE = re.compile(
    r"CREATE\s+INDEX\s+(?:IF\s+NOT\s+EXISTS\s+)?[\w{}\"'-]+\s+ON\s+embeddings\s+"
    r"USING\s+(?:hnsw|ivfflat)\s*\(\s*embedding\b",
    re.IGNORECASE,
)


def _flatten(source: str) -> str:
    """Flatten Python source so embedded DDL is greppable as one statement.

    Migrations assemble their SQL with f-strings and implicit string
    concatenation spread over several lines. Dropping the quote characters
    and f-prefixes and collapsing whitespace reveals the statement roughly
    as Postgres will receive it.
    """
    return re.sub(r"\s+", " ", re.sub(r"[fFrR]*[\"']", " ", source))


def _migration_revisions():
    """Yield (revision, down_revision, path, raw_source) per version file."""
    for path in sorted(VERSIONS_DIR.glob("*.py")):
        source = path.read_text()
        tree = ast.parse(source)
        rev = down = None
        # Migrations use either plain assigns (revision = "...") or annotated
        # ones (revision: str = "..."), so handle both node types.
        for node in ast.walk(tree):
            if not isinstance(node, (ast.Assign, ast.AnnAssign)):
                continue
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if not isinstance(target, ast.Name):
                    continue
                try:
                    value = ast.literal_eval(node.value)
                except (ValueError, SyntaxError):
                    continue
                if target.id == "revision":
                    rev = value
                elif target.id == "down_revision":
                    down = value
        if rev is not None:
            yield rev, down, path, source


def _migration_graph():
    return {rev: down for rev, down, _p, _s in _migration_revisions()}


def _ancestors(rev, graph):
    """All revisions rev depends on, transitively (merge parents included)."""
    seen = set()
    stack = [graph.get(rev)]
    while stack:
        current = stack.pop()
        if current is None or current in seen:
            continue
        seen.add(current)
        for parent in (current if isinstance(current, tuple) else (current,)):
            stack.append(graph.get(parent))
    return seen


def _vector_index_migrations():
    """Migrations whose flattened source creates a vector index on embeddings."""
    return [
        (rev, path, source)
        for rev, _down, path, source in _migration_revisions()
        if "embeddings" in source and VECTOR_INDEX_RE.search(_flatten(source))
    ]


class TestSchemaSqlVectorIndex:
    def test_schema_sql_has_vector_index_on_embedding(self):
        """Fresh databases (schema.sql) get an indexed embedding column."""
        assert VECTOR_INDEX_RE.search(SCHEMA_SQL.read_text()), (
            "schema.sql must create an HNSW or IVFFlat index on embeddings.embedding"
        )


class TestMigrationVectorIndex:
    def test_migration_chain_adds_vector_index_on_embedding(self):
        """The active migration chain reaches a migration creating the index."""
        graph = _migration_graph()

        # A single head keeps `alembic upgrade head` unambiguous.
        referenced = set()
        for down in graph.values():
            if down is not None:
                referenced.update(down if isinstance(down, tuple) else [down])
        heads = [rev for rev in graph if rev not in referenced]
        assert len(heads) == 1, f"expected a single migration head, got {heads}"
        head = heads[0]

        creating = _vector_index_migrations()
        assert creating, (
            "no Alembic migration creates an HNSW or IVFFlat index on "
            "embeddings.embedding"
        )

        reachable = {head} | _ancestors(head, graph)
        for rev, path, _source in creating:
            assert rev in reachable, (
                f"{path.name} creates the vector index but revision {rev} is not "
                f"reachable from head {head}"
            )

    def test_vector_index_migration_guards_non_postgres(self):
        """The index migration no-ops on SQLite and pgvector-less databases.

        The embeddings table itself is skipped when pgvector is unavailable
        (see 0000_baseline), so creating the index unconditionally would
        fail migrations on those deployments.
        """
        assert _vector_index_migrations(), "no vector index migration present"
        for _rev, path, source in _vector_index_migrations():
            assert 'bind.dialect.name != "postgresql"' in source, (
                f"{path.name} must skip non-postgresql dialects"
            )
            assert "pg_extension" in source or "_pgvector_enabled" in source, (
                f"{path.name} must skip databases without the pgvector extension"
            )
            assert "get_table_names" in source or "embeddings" in _flatten(source), (
                f"{path.name} must tolerate a missing embeddings table"
            )
