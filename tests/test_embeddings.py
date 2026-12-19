"""Tests for embedding model revision pinning (reasons_service.embeddings)."""

import re
from unittest.mock import MagicMock, patch

import numpy as np
import pytest

from reasons_service import embeddings


@pytest.fixture(autouse=True)
def reset_model_singleton():
    """Keep the lazy model singleton from leaking between tests."""
    original = embeddings._model
    embeddings._model = None
    yield
    embeddings._model = original


# --- Revision pin ---


_SHA1_RE = re.compile(r"^[0-9a-f]{40}$")


class TestEmbedModelRevisionPin:
    """EMBED_MODEL must be pinned to a specific HuggingFace revision."""

    def test_revision_is_a_git_sha(self):
        assert embeddings.EMBED_MODEL_REVISION, "revision must not be empty"
        assert _SHA1_RE.match(embeddings.EMBED_MODEL_REVISION), (
            "EMBED_MODEL_REVISION must be a full 40-character git commit sha"
        )

    def test_revision_pin_reaches_fastembed(self):
        """TextEmbedding must be constructed with the pinned revision."""
        fake_model = MagicMock()
        with patch("fastembed.TextEmbedding", return_value=fake_model) as te:
            assert embeddings._get_model() is fake_model
            te.assert_called_once_with(
                embeddings.EMBED_MODEL, revision=embeddings.EMBED_MODEL_REVISION
            )

    def test_model_is_singleton(self):
        """The model is constructed once and reused on subsequent calls."""
        fake_model = MagicMock()
        with patch("fastembed.TextEmbedding", return_value=fake_model) as te:
            first = embeddings._get_model()
            second = embeddings._get_model()
            assert first is second
            te.assert_called_once()

    def test_embed_query_uses_pinned_model(self):
        fake_model = MagicMock()
        fake_model.embed.return_value = iter([np.array([0.1, 0.2, 0.3])])
        with patch("fastembed.TextEmbedding", return_value=fake_model) as te:
            assert embeddings.embed_query("hello") == [0.1, 0.2, 0.3]
            fake_model.embed.assert_called_once_with(["hello"])
            te.assert_called_once_with(
                embeddings.EMBED_MODEL, revision=embeddings.EMBED_MODEL_REVISION
            )


# --- SQLite guard (unchanged behavior) ---


class TestBuildEmbeddingsSkippedOnSqlite:
    def test_returns_zero_counts_on_sqlite(self):
        with patch("reasons_service.embeddings.settings") as mock_settings:
            mock_settings.db_backend = "sqlite"
            assert embeddings.build_embeddings("00000000-0000-0000-0000-000000000001") == {
                "entries": 0,
                "beliefs": 0,
                "sources": 0,
            }
