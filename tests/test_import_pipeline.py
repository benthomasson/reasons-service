"""Tests for the import pipeline identity handling (issue #96).

Covers the canonical helpers shared by every import path
(scripts/import_common.py) and the deduplication guard added to the
import endpoints (reasons_service/api/data.py), which together prevent the
same knowledge entering the system under two different identities.
"""

import asyncio
import importlib.util
import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch
from uuid import UUID

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

# Use the SQLite backend so the data router (and its DB engine) can be
# imported without asyncpg installed.
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite://")
os.environ.setdefault("DATABASE_URL_SYNC", "sqlite://")

# The import scripts are not part of a package; load the shared helpers
# directly from scripts/.
_spec = importlib.util.spec_from_file_location(
    "import_common", REPO_ROOT / "scripts" / "import_common.py"
)
import_common = importlib.util.module_from_spec(_spec)
sys.modules["import_common"] = import_common
_spec.loader.exec_module(import_common)

FAKE_DOMAIN_ID = UUID("00000000-0000-0000-0000-000000000001")


# --- canonical slug generation ---


class TestNormalizeSlug:
    def test_bare_slug_without_cluster(self):
        assert import_common.normalize_slug("my-doc") == "my-doc"

    def test_cluster_prefix(self):
        assert import_common.normalize_slug("my-doc", "cluster-a") == "cluster-a/my-doc"

    def test_cluster_prefix_is_deterministic(self):
        """The same file in the same cluster always maps to the same slug."""
        assert import_common.normalize_slug("my-doc", "cluster-a") == \
            import_common.normalize_slug("my-doc", "cluster-a")

    def test_different_clusters_yield_distinct_slugs(self):
        assert import_common.normalize_slug("my-doc", "a") != \
            import_common.normalize_slug("my-doc", "b")

    def test_strips_stray_slashes(self):
        assert import_common.normalize_slug("/my-doc/", None) == "my-doc"
        assert import_common.normalize_slug("my-doc", "/cluster/") == "cluster/my-doc"


# --- frontmatter parsing ---


class TestParseFrontmatter:
    def test_source_key(self):
        url, body = import_common.parse_frontmatter(
            "---\nsource: https://example.com/a\n---\nBody text"
        )
        assert url == "https://example.com/a"
        assert body == "Body text"

    def test_source_url_key(self):
        """source_url: must be recognized by every import path."""
        url, body = import_common.parse_frontmatter(
            "---\nsource_url: https://example.com/b\n---\nBody text"
        )
        assert url == "https://example.com/b"
        assert body == "Body text"

    def test_source_id_is_not_a_url(self):
        url, _ = import_common.parse_frontmatter(
            "---\nsource_id: some-internal-id\n---\nBody text"
        )
        assert url is None

    def test_source_hash_is_not_a_url(self):
        url, _ = import_common.parse_frontmatter(
            "---\nsource_hash: abc123\n---\nBody text"
        )
        assert url is None

    def test_source_url_wins_over_source(self):
        url, _ = import_common.parse_frontmatter(
            "---\nsource: https://example.com/old\nsource_url: https://example.com/new\n---\nBody"
        )
        assert url == "https://example.com/new"

    def test_no_frontmatter(self):
        url, body = import_common.parse_frontmatter("Just body text")
        assert url is None
        assert body == "Just body text"

    def test_body_excludes_frontmatter(self):
        _, body = import_common.parse_frontmatter(
            "---\nsource: https://example.com/a\n---\n\none two three"
        )
        assert body.strip() == "one two three"


# --- shared file discovery ---


class TestFindSources:
    def _write(self, path: Path, name: str, content: str):
        path.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(content)

    def test_bare_slug_matches_import_expert_format(self, tmp_path):
        self._write(tmp_path, "doc.md", "# Title\n\nBody")
        sources = import_common.find_sources(tmp_path)
        assert len(sources) == 1
        assert sources[0]["slug"] == "doc"
        assert sources[0]["url"] is None

    def test_cluster_slug_matches_import_meta_expert_format(self, tmp_path):
        self._write(tmp_path, "doc.md", "---\nsource_url: https://example.com/x\n---\nBody")
        sources = import_common.find_sources(tmp_path, cluster="cluster-a")
        assert sources[0]["slug"] == "cluster-a/doc"
        assert sources[0]["url"] == "https://example.com/x"

    def test_same_identity_attributes_via_both_import_paths(self, tmp_path):
        """import_expert and import_meta_expert must derive the same
        identity attributes for the same file content — the core of
        issue #96: no path-dependent identity."""
        content = "---\nsource_url: https://example.com/x\nsource: https://example.com/y\n---\nBody"
        self._write(tmp_path, "doc.md", content)

        bare = import_common.find_sources(tmp_path)[0]
        clustered = import_common.find_sources(tmp_path, cluster="c")[0]

        assert bare["url"] == clustered["url"] == "https://example.com/x"
        assert bare["content"] == clustered["content"]
        assert bare["word_count"] == clustered["word_count"]
        # Slugs differ only by the canonical cluster prefix.
        assert clustered["slug"] == f"c/{bare['slug']}"


class TestFindEntries:
    def test_deterministic_id(self, tmp_path):
        (tmp_path / "entry.md").write_text("# Title\n\nBody")
        first = import_common.find_entries(tmp_path)
        (tmp_path / "entry.md").write_text("# Title\n\nBody")
        second = import_common.find_entries(tmp_path)
        assert first[0]["id"] == second[0]["id"]

    def test_topic_is_stem_and_title_from_heading(self, tmp_path):
        (tmp_path / "my-entry.md").write_text("# My Heading\n\nBody")
        entries = import_common.find_entries(tmp_path)
        assert entries[0]["topic"] == "my-entry"
        assert entries[0]["title"] == "My Heading"


# --- missing directory warnings ---


class TestWarnMissingDir:
    def test_missing_dir_warns_on_stderr(self, tmp_path, capsys):
        result = import_common.warn_missing_dir(tmp_path / "nope", "sources")
        assert result is False
        err = capsys.readouterr().err
        assert "WARNING" in err
        assert "sources" in err
        assert "NOT imported" in err

    def test_existing_dir_returns_true_quietly(self, tmp_path, capsys):
        (tmp_path / "sources").mkdir()
        assert import_common.warn_missing_dir(tmp_path / "sources", "sources") is True
        assert capsys.readouterr().err == ""


# --- claim text normalization (belief dedup) ---


class TestNormalizeClaimText:
    def test_whitespace_and_case_insensitive(self):
        from reasons_service.api.data import _normalize_claim_text
        assert _normalize_claim_text("  FastAPI   is   Great ") == \
            _normalize_claim_text("fastapi is great")

    def test_distinct_texts_stay_distinct(self):
        from reasons_service.api.data import _normalize_claim_text
        assert _normalize_claim_text("belief one") != _normalize_claim_text("belief two")


# --- belief import deduplication ---


def _make_rms(nodes):
    """Build a fake rms_api backed by an in-memory node store."""
    store = {n["id"]: dict(n) for n in nodes}

    def get_status(domain_id, visible_to=None):
        return {"nodes": [dict(n) for n in store.values()]}

    def add_node(domain_id, node_id, text, source=""):
        if node_id in store:
            raise ValueError(node_id)
        store[node_id] = {"id": node_id, "text": text, "truth_value": "IN"}

    def update_node(domain_id, node_id, text=None, source=None):
        if node_id not in store:
            raise KeyError(node_id)
        if text is not None:
            store[node_id]["text"] = text

    def retract_node(domain_id, node_id):
        store[node_id]["truth_value"] = "OUT"

    def assert_node(domain_id, node_id):
        store[node_id]["truth_value"] = "IN"

    mock = MagicMock(spec=["get_status", "add_node", "update_node",
                           "retract_node", "assert_node"])
    mock.get_status.side_effect = get_status
    mock.add_node.side_effect = add_node
    mock.update_node.side_effect = update_node
    mock.retract_node.side_effect = retract_node
    mock.assert_node.side_effect = assert_node
    return mock, store


class TestImportBeliefsDedup:
    def _run_import(self, claims):
        from reasons_service.api import data as data_module

        request = MagicMock()
        request.state.user.identity = "tester"
        payload = data_module.ClaimsImportRequest(claims=claims)
        return asyncio.run(
            data_module.import_beliefs(FAKE_DOMAIN_ID, payload, request)
        )
    def test_same_text_new_id_folds_into_existing_node(self):
        """A claim whose text matches an existing belief must NOT create a
        second node ID (a phantom belief with an independent truth value)
        — it updates and retracts/asserts the existing node."""
        from reasons_service.api import data as data_module

        mock, store = _make_rms([
            {"id": "b1", "text": "FastAPI is great", "truth_value": "IN"},
        ])
        with patch.object(data_module, "rms_api", mock), \
             patch.object(data_module, "fire_audit", MagicMock()):
            result = self._run_import([
                {"id": "b2", "text": "  FastAPI   IS great  ", "status": "OUT"},
            ])

        assert result["imported"] == 0
        assert result["duplicates"] == 1
        assert "b2" not in store
        assert store["b1"]["truth_value"] == "OUT"

    def test_duplicate_in_status_asserts_existing_node(self):
        from reasons_service.api import data as data_module

        mock, store = _make_rms([
            {"id": "b1", "text": "FastAPI is great", "truth_value": "OUT"},
        ])
        with patch.object(data_module, "rms_api", mock), \
             patch.object(data_module, "fire_audit", MagicMock()):
            result = self._run_import([
                {"id": "b-phantom", "text": "fastapi is great", "status": "IN"},
            ])

        assert result["imported"] == 0
        assert result["duplicates"] == 1
        assert store["b1"]["truth_value"] == "IN"
        assert "b-phantom" not in store

    def test_genuinely_new_claim_is_imported(self):
        from reasons_service.api import data as data_module

        mock, store = _make_rms([
            {"id": "b1", "text": "FastAPI is great", "truth_value": "IN"},
        ])
        with patch.object(data_module, "rms_api", mock), \
             patch.object(data_module, "fire_audit", MagicMock()):
            result = self._run_import([
                {"id": "b3", "text": "A brand new claim", "status": "IN"},
            ])

        assert result["imported"] == 1
        assert result["duplicates"] == 0
        assert store["b3"]["truth_value"] == "IN"

    def test_same_id_same_content_is_unchanged(self):
        from reasons_service.api import data as data_module

        mock, _ = _make_rms([
            {"id": "b1", "text": "FastAPI is great", "truth_value": "IN"},
        ])
        with patch.object(data_module, "rms_api", mock), \
             patch.object(data_module, "fire_audit", MagicMock()):
            result = self._run_import([
                {"id": "b1", "text": "FastAPI is great", "status": "IN"},
            ])

        assert result["unchanged"] == 1
        assert result["imported"] == 0
        assert result["duplicates"] == 0

    def test_duplicate_within_same_batch_is_not_added_twice(self):
        """Two claims in one batch with identical text resolve to one node."""
        from reasons_service.api import data as data_module

        mock, store = _make_rms([])
        with patch.object(data_module, "rms_api", mock), \
             patch.object(data_module, "fire_audit", MagicMock()):
            result = self._run_import([
                {"id": "x1", "text": "Duplicated claim text", "status": "IN"},
                {"id": "x2", "text": "duplicated   claim TEXT", "status": "IN"},
            ])

        assert result["imported"] == 1
        assert result["duplicates"] == 1
        assert "x2" not in store


# --- source import deduplication ---


class FakeSourceRow:
    def __init__(self, slug, content, title=None):
        self.slug = slug
        self.content = content
        self.title = title
        self.id = f"id-{slug}"


class FakeResult:
    def __init__(self, rows=None, one=None):
        self._rows = rows or []
        self._one = one

    def all(self):
        return self._rows

    def scalar_one_or_none(self):
        return self._one


class FakeSession:
    """Mimics the AsyncSession surface used by import_sources.

    Classifies queries by their compiled shape:
    - content index: SELECT sources.slug, sources.content FROM sources
    - slug lookup:   SELECT sources.id, ... FROM sources ... slug = :slug_1
    """

    def __init__(self, existing):
        self.existing = existing  # slug -> FakeSourceRow
        self.added = []

    async def execute(self, stmt, *a, **kw):
        compiled = " ".join(str(stmt).split())
        try:
            cparams = stmt.compile().params
        except Exception:
            cparams = {}

        if "SELECT sources.slug , sources.content" in compiled or \
           "SELECT sources.slug, sources.content" in compiled:
            rows = [MagicMock(slug=s, content=r.content)
                    for s, r in self.existing.items()]
            return FakeResult(rows=rows)
        if compiled.startswith("SELECT sources.id") or " SELECT sources.id" in compiled:
            return FakeResult(one=self.existing.get(cparams.get("slug_1")))
        return FakeResult()

    def add(self, obj):
        self.added.append(obj)

    async def flush(self):
        pass

    async def commit(self):
        pass


class TestImportSourcesDedup:
    """The sources import endpoint must not create a second identity for
    content that already exists under a different slug (cluster-prefixed
    vs. bare — the identity ambiguity from issue #96)."""

    def _run_import(self, session, sources):
        from reasons_service.api import data as data_module

        request = MagicMock()
        request.state.user.identity = "tester"
        payload = data_module.SourcesImportRequest(sources=[
            data_module.SourceImport(**s) for s in sources
        ])
        return asyncio.run(
            data_module.import_sources(FAKE_DOMAIN_ID, payload, request, session)
        )

    def test_duplicate_content_under_new_slug_is_skipped(self):
        from reasons_service.api import data as data_module

        session = FakeSession({
            "cluster-a/doc": FakeSourceRow("cluster-a/doc", "Shared body", "Doc"),
        })
        with patch.object(data_module, "fire_audit", MagicMock()):
            result = self._run_import(session, [
                {"slug": "doc", "content": "Shared body", "word_count": 2},
            ])

        assert result["imported"] == 0
        assert result["duplicates"] == 1
        # No phantom source row was created for the bare slug.
        assert [getattr(o, "slug", None) for o in session.added].count("doc") == 0

    def test_same_slug_same_content_is_unchanged(self):
        from reasons_service.api import data as data_module

        session = FakeSession({"doc": FakeSourceRow("doc", "Shared body", "Doc")})
        with patch.object(data_module, "fire_audit", MagicMock()):
            result = self._run_import(session, [
                {"slug": "doc", "content": "Shared body", "word_count": 2, "title": "Doc"},
            ])

        assert result["unchanged"] == 1
        assert result["duplicates"] == 0

    def test_genuinely_new_source_is_imported(self):
        from reasons_service.api import data as data_module

        session = FakeSession({"doc": FakeSourceRow("doc", "Shared body", "Doc")})
        with patch.object(data_module, "fire_audit", MagicMock()):
            result = self._run_import(session, [
                {"slug": "other", "content": "Different body", "word_count": 2},
            ])

        assert result["imported"] == 1
        assert result["duplicates"] == 0
        assert any(getattr(o, "slug", None) == "other" for o in session.added)

    def test_duplicate_within_same_batch_is_skipped(self):
        from reasons_service.api import data as data_module

        session = FakeSession({})
        with patch.object(data_module, "fire_audit", MagicMock()):
            result = self._run_import(session, [
                {"slug": "a", "content": "Same body", "word_count": 2},
                {"slug": "b", "content": "Same body", "word_count": 2},
            ])

        assert result["imported"] == 1
        assert result["duplicates"] == 1
        assert [getattr(o, "slug", None) for o in session.added].count("b") == 0
