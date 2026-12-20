"""Tests for the indexed vector-search path (pgvector).

Covers reasons_service.embeddings.vector_search and
reasons_service.db.search.search_embeddings.  The PostgreSQL query path is
exercised with a fake sync session so no database is required.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import UUID

import pytest

from reasons_service.db.search import search_embeddings
from reasons_service.embeddings import vector_search


DOMAIN_ID = UUID("00000000-0000-0000-0000-000000000001")
QUERY_VECTOR = [0.1] * 384


class FakeResult:
    """Mimics a SQLAlchemy result with .all()."""

    def __init__(self, rows):
        self._rows = rows

    def all(self):
        return self._rows


class TestVectorSearchPostgreSQL:
    """vector_search() should issue a cosine-distance query on PostgreSQL."""

    @patch("reasons_service.embeddings.Embedding", object())  # pgvector present
    @patch("reasons_service.embeddings.embed_query")
    @patch("reasons_service.embeddings.get_sync_session")
    @patch("reasons_service.embeddings.settings")
    def test_uses_cosine_distance_operator(self, mock_settings, mock_session_fn,
                                            mock_embed):
        mock_settings.db_backend = "postgresql"
        mock_embed.return_value = QUERY_VECTOR
        session = MagicMock()
        session.__enter__ = MagicMock(return_value=session)
        session.__exit__ = MagicMock(return_value=False)
        session.execute.return_value = FakeResult([])
        mock_session_fn.return_value = session

        result = vector_search(DOMAIN_ID, "what is event routing?", limit=10)

        assert result == []
        sql, params = session.execute.call_args[0]
        sql = str(sql)  # TextClause → plain SQL string
        assert "<=>" in sql
        assert "ORDER BY embedding <=> CAST(:qv AS vector)" in sql
        assert "WHERE domain_id = :pid" in sql
        # CLAUDE.md: use CAST(:param AS vector), not ::vector, for binding
        assert "::vector" not in sql
        assert params["pid"] == str(DOMAIN_ID)
        assert params["lim"] == 10
        # Vector is passed as its string literal for the cast
        assert params["qv"] == str(QUERY_VECTOR)

    @patch("reasons_service.embeddings.Embedding", object())
    @patch("reasons_service.embeddings.embed_query")
    @patch("reasons_service.embeddings.get_sync_session")
    @patch("reasons_service.embeddings.settings")
    def test_maps_rows_to_dicts(self, mock_settings, mock_session_fn, mock_embed):
        mock_settings.db_backend = "postgresql"
        mock_embed.return_value = QUERY_VECTOR
        session = MagicMock()
        session.__enter__ = MagicMock(return_value=session)
        session.__exit__ = MagicMock(return_value=False)
        session.execute.return_value = FakeResult([
            SimpleNamespace(source_table="entries", source_id="e1",
                            label="My Entry", distance=0.12),
        ])
        mock_session_fn.return_value = session

        result = vector_search(DOMAIN_ID, "query")

        assert len(result) == 1
        row = result[0]
        assert row["source_table"] == "entries"
        assert row["source_id"] == "e1"
        assert row["label"] == "My Entry"
        assert row["distance"] == pytest.approx(0.12)


class TestVectorSearchUnavailable:
    """The vector path must degrade to an empty result, never raise."""

    @patch("reasons_service.embeddings.settings")
    def test_sqlite_returns_empty(self, mock_settings):
        mock_settings.db_backend = "sqlite"
        assert vector_search(DOMAIN_ID, "query") == []

    @patch("reasons_service.embeddings.Embedding", None)  # pgvector missing
    @patch("reasons_service.embeddings.settings")
    def test_no_pgvector_returns_empty(self, mock_settings):
        mock_settings.db_backend = "postgresql"
        assert vector_search(DOMAIN_ID, "query") == []

    @patch("reasons_service.embeddings.Embedding", object())
    @patch("reasons_service.embeddings.embed_query")
    @patch("reasons_service.embeddings.settings")
    def test_embed_failure_returns_empty(self, mock_settings, mock_embed):
        mock_settings.db_backend = "postgresql"
        mock_embed.side_effect = RuntimeError("model files missing")
        assert vector_search(DOMAIN_ID, "query") == []


class TestSearchEmbeddings:
    """search_embeddings() formats vector results like the FTS helpers."""

    @patch("reasons_service.db.search.settings")
    def test_sqlite_returns_empty(self, mock_settings):
        mock_settings.db_backend = "sqlite"
        context, sources = search_embeddings(DOMAIN_ID, "query")
        assert context == ""
        assert sources == []

    @patch("reasons_service.db.search.settings")
    @patch("reasons_service.embeddings.vector_search")
    def test_formats_context_and_sources(self, mock_vs, mock_settings):
        mock_settings.db_backend = "postgresql"
        mock_vs.return_value = [
            {"source_table": "entries", "source_id": "e1",
             "label": "Event Routing", "distance": 0.1},
        ]

        context, sources = search_embeddings(DOMAIN_ID, "event routing", limit=5)

        mock_vs.assert_called_once_with(DOMAIN_ID, "event routing", 5)
        assert "[1] entries:e1 — Event Routing" in context
        assert len(sources) == 1
        assert sources[0].cite_key == "entries:e1"
        assert sources[0].slug == "entries:e1"
        assert sources[0].category == "Supporting"

    @patch("reasons_service.db.search.settings")
    @patch("reasons_service.embeddings.vector_search")
    def test_no_rows_returns_empty(self, mock_vs, mock_settings):
        mock_settings.db_backend = "postgresql"
        mock_vs.return_value = []
        context, sources = search_embeddings(DOMAIN_ID, "query")
        assert context == ""
        assert sources == []

    @patch("reasons_service.db.search.settings")
    @patch("reasons_service.embeddings.vector_search")
    def test_vector_failure_returns_empty(self, mock_vs, mock_settings):
        """A pgvector failure must not break the FTS retrieval paths."""
        mock_settings.db_backend = "postgresql"
        mock_vs.side_effect = RuntimeError("operator does not exist")
        context, sources = search_embeddings(DOMAIN_ID, "query")
        assert context == ""
        assert sources == []

    @patch("reasons_service.db.search.settings")
    @patch("reasons_service.embeddings.vector_search")
    def test_falls_back_to_source_id_when_label_missing(self, mock_vs, mock_settings):
        mock_settings.db_backend = "postgresql"
        mock_vs.return_value = [
            {"source_table": "sources", "source_id": "docs/intro",
             "label": None, "distance": 0.2},
        ]
        context, sources = search_embeddings(DOMAIN_ID, "query")
        assert "[1] sources:docs/intro — docs/intro" in context
        assert sources[0].label == '"docs/intro"'
