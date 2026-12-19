"""Tests for the baseline alembic migration (alembic/versions/0000_baseline.py).

Covers issue #133: when the PostgreSQL `vector` (pgvector) extension is
absent, the migration must not silently omit the `embeddings` table —
it has to say so, so a developer debugging a missing table on a fresh
instance can tell the `_pgvector_enabled` check filtered it out.
"""

import importlib.util
import logging
import logging.config
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

BASELINE_PATH = (
    Path(__file__).resolve().parent.parent / "alembic" / "versions" / "0000_baseline.py"
)

LOGGER_NAME = "alembic.runtime.migration"


@pytest.fixture(scope="module")
def baseline():
    """Load 0000_baseline.py as a module (alembic/versions has no __init__.py)."""
    spec = importlib.util.spec_from_file_location("baseline_0000", BASELINE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _bind(dialect_name):
    bind = MagicMock()
    bind.dialect.name = dialect_name
    return bind


def _modelled_tables(baseline):
    return {t.name for t in baseline.Base.metadata.sorted_tables}


def _has_embeddings_model(baseline):
    """The Embedding model only exists when the pgvector package imports."""
    return "embeddings" in _modelled_tables(baseline)


@pytest.fixture
def create_all(baseline):
    """Patch out metadata.create_all and report the tables it was handed."""
    with patch.object(baseline.Base.metadata, "create_all") as mocked:
        yield mocked


class TestSkipEmitsWarning:
    """A missing pgvector extension must not skip `embeddings` silently."""

    @patch("alembic.op.get_bind")
    def test_warns_when_pgvector_absent(
        self, mock_get_bind, baseline, caplog, create_all
    ):
        mock_get_bind.return_value = _bind("postgresql")
        with patch.object(baseline, "_pgvector_enabled", return_value=False):
            with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
                baseline.upgrade()

        warnings = [r for r in caplog.records if r.levelno >= logging.WARNING]
        assert warnings, "no warning was logged when the vector extension is absent"
        assert any(
            "embeddings" in r.getMessage() for r in warnings
        ), caplog.text

    @patch("alembic.op.get_bind")
    def test_no_warning_when_pgvector_present(
        self, mock_get_bind, baseline, caplog, create_all
    ):
        mock_get_bind.return_value = _bind("postgresql")
        with patch.object(baseline, "_pgvector_enabled", return_value=True):
            with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
                baseline.upgrade()

        assert not [
            r for r in caplog.records if r.levelno >= logging.WARNING
        ], caplog.text

    @patch("alembic.op.get_bind")
    def test_no_warning_on_sqlite(self, mock_get_bind, baseline, caplog, create_all):
        # SQLite cannot have the extension, but the migration must not warn:
        # the embeddings table is simply not modelled there.
        mock_get_bind.return_value = _bind("sqlite")
        with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
            baseline.upgrade()

        assert not [
            r for r in caplog.records if r.levelno >= logging.WARNING
        ], caplog.text

    @patch("alembic.op.get_bind")
    def test_warning_is_a_real_log_record(self, mock_get_bind, baseline, caplog, create_all):
        """The message goes through logging, not print/warnings."""
        mock_get_bind.return_value = _bind("postgresql")
        with patch.object(baseline, "_pgvector_enabled", return_value=False):
            with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
                baseline.upgrade()

        assert any(r.name == LOGGER_NAME for r in caplog.records), caplog.text


class TestTableFiltering:
    """The filter itself is unchanged: skip only embeddings, only on postgres."""

    @pytest.fixture(autouse=True)
    def _skip_if_no_pgvector_model(self, baseline):
        if not _has_embeddings_model(baseline):
            pytest.skip("pgvector not installed; embeddings table not modelled")

    @patch("alembic.op.get_bind")
    def test_embeddings_excluded_when_pgvector_absent(
        self, mock_get_bind, baseline, create_all
    ):
        mock_get_bind.return_value = _bind("postgresql")
        with patch.object(baseline, "_pgvector_enabled", return_value=False):
            baseline.upgrade()

        tables = create_all.call_args.kwargs["tables"]
        created = {t.name for t in tables}
        assert "embeddings" not in created
        # Everything else is still created.
        assert _modelled_tables(baseline) - {"embeddings"} == created

    @patch("alembic.op.get_bind")
    def test_embeddings_included_when_pgvector_present(
        self, mock_get_bind, baseline, create_all
    ):
        mock_get_bind.return_value = _bind("postgresql")
        with patch.object(baseline, "_pgvector_enabled", return_value=True):
            baseline.upgrade()

        tables = create_all.call_args.kwargs["tables"]
        assert {t.name for t in tables} == _modelled_tables(baseline)

    @patch("alembic.op.get_bind")
    def test_embeddings_included_on_sqlite(self, mock_get_bind, baseline, create_all):
        # If the table is modelled, the sqlite path creates it too —
        # the postgres-only check must not leak into other dialects.
        mock_get_bind.return_value = _bind("sqlite")
        baseline.upgrade()

        tables = create_all.call_args.kwargs["tables"]
        assert {t.name for t in tables} == _modelled_tables(baseline)


class TestWarningSurvivesAlembicLoggingConfig:
    """The warning must reach the console under alembic.ini's logging config.

    alembic/env.py calls ``fileConfig(alembic.ini)`` before running any
    migration, which reconfigures the logging tree and — by default — disables
    loggers it does not know about. The skip message has to survive that, or
    `alembic upgrade head` stays silent and the table is still missing.
    """

    CONFIG_PATH = BASELINE_PATH.parent.parent.parent / "alembic.ini"

    @contextmanager
    def _alembic_ini_config(self):
        """Apply alembic.ini's logging config, then restore the prior state.

        Mirrors what alembic/env.py does (fileConfig with defaults, i.e.
        disable_existing_loggers=True) without leaking disabled loggers or
        handlers into the rest of the test session.
        """
        root = logging.getLogger()
        manager = root.manager
        saved_root = (root.level, list(root.handlers), list(root.filters))
        saved_loggers = {
            name: (obj.disabled, obj.level, list(obj.handlers), list(obj.filters))
            for name, obj in list(manager.loggerDict.items())
            if isinstance(obj, logging.Logger)
        }
        try:
            logging.config.fileConfig(str(self.CONFIG_PATH))
            yield
        finally:
            for name, obj in list(manager.loggerDict.items()):
                if isinstance(obj, logging.Logger) and name in saved_loggers:
                    disabled, level, handlers, filters = saved_loggers[name]
                    obj.disabled = disabled
                    obj.setLevel(level)
                    obj.handlers[:] = handlers
                    obj.filters[:] = filters
            for name in [n for n in manager.loggerDict if n not in saved_loggers]:
                del manager.loggerDict[name]
            root.setLevel(saved_root[0])
            root.handlers[:] = saved_root[1]
            root.filters[:] = saved_root[2]

    def test_warning_visible_after_fileconfig(self, baseline):
        records = []

        class _Capture(logging.Handler):
            def emit(self, record):
                records.append(record)

        with self._alembic_ini_config():
            assert not logging.getLogger(LOGGER_NAME).disabled, (
                "alembic.ini's logging config disabled the migration logger, "
                "so the skip warning would never be shown"
            )
            capture = _Capture(level=logging.WARNING)
            logging.getLogger().addHandler(capture)
            try:
                with patch(
                    "alembic.op.get_bind", return_value=_bind("postgresql")
                ):
                    with patch.object(
                        baseline, "_pgvector_enabled", return_value=False
                    ):
                        with patch.object(baseline.Base.metadata, "create_all"):
                            baseline.upgrade()
            finally:
                logging.getLogger().removeHandler(capture)

        warnings = [r for r in records if r.levelno >= logging.WARNING]
        assert any("embeddings" in r.getMessage() for r in warnings), [
            r.getMessage() for r in records
        ]
