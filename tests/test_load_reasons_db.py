"""Tests for scripts/load_reasons_db.py — provenance trail preservation on import.

Issue #95: the import pipeline deleted `rms_propagation_log` (the only record of
how each belief reached its current truth value) when re-importing into an
existing domain, destroying the provenance trail. The propagation log must be
preserved and the import itself must be logged as a distinct provenance entry.
"""

import importlib.util
import json
import sqlite3
import sys
import tempfile
import types
import unittest
import uuid
from pathlib import Path
from unittest.mock import MagicMock, patch

SCRIPT_PATH = Path(__file__).resolve().parent.parent / "scripts" / "load_reasons_db.py"

# psycopg is an optional dependency (only present in the "postgres" extra).
# Stub it so the script module imports cleanly regardless of environment.
if "psycopg" not in sys.modules:
    sys.modules["psycopg"] = types.ModuleType("psycopg")


def _load_script():
    """Import scripts/load_reasons_db.py as a module (it is not a package)."""
    spec = importlib.util.spec_from_file_location("load_reasons_db", SCRIPT_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["load_reasons_db"] = module
    spec.loader.exec_module(module)
    return module


def _make_source_db(tmp_path, nodes=(), justifications=(), nogoods=()):
    """Create a minimal reasons.db (SQLite) in the format the script reads."""
    db_file = tmp_path / "reasons.db"
    conn = sqlite3.connect(str(db_file))
    conn.execute(
        "CREATE TABLE nodes ("
        "  id TEXT PRIMARY KEY, text TEXT NOT NULL,"
        "  truth_value TEXT NOT NULL DEFAULT 'IN', source TEXT DEFAULT '',"
        "  source_hash TEXT DEFAULT '', date TEXT DEFAULT '', metadata_json TEXT)"
    )
    conn.execute(
        "CREATE TABLE justifications ("
        "  node_id TEXT NOT NULL, type TEXT NOT NULL,"
        "  antecedents_json TEXT NOT NULL DEFAULT '[]',"
        "  outlist_json TEXT NOT NULL DEFAULT '[]', label TEXT DEFAULT '')"
    )
    conn.execute(
        "CREATE TABLE nogoods ("
        "  id TEXT PRIMARY KEY, nodes_json TEXT NOT NULL DEFAULT '[]')"
    )
    for n in nodes:
        conn.execute(
            "INSERT INTO nodes (id, text, truth_value, source, source_hash, date, metadata_json) "
            "VALUES (?, ?, ?, '', '', '', '{}')",
            n,
        )
    for j in justifications:
        conn.execute(
            "INSERT INTO justifications (node_id, type, antecedents_json, outlist_json, label) "
            "VALUES (?, ?, ?, ?, '')",
            j,
        )
    for ng in nogoods:
        conn.execute("INSERT INTO nogoods (id, nodes_json) VALUES (?, ?)", ng)
    conn.commit()
    conn.close()
    return db_file


class _FakeCursor:
    """Records executed SQL/params so tests can assert on the import behavior."""

    def __init__(self, existing_domain_id=None):
        self.executed = []          # (sql, params) tuples
        self.domain_id = existing_domain_id or str(uuid.uuid4())
        self._has_domain = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))

    def fetchone(self):
        if not self.executed:
            return (self.domain_id,)
        sql = self.executed[-1][0]
        if sql.startswith("SELECT id FROM domains"):
            # First SELECT resolves the domain; the INSERT ... RETURNING id is
            # only reached when the domain does not exist.
            return (self.domain_id,) if self._has_domain else None
        if sql.startswith("INSERT INTO domains"):
            return (self.domain_id,)
        return None


class TestImportPreservesPropagationLog(unittest.TestCase):
    def _run_import(self, cursor, db_file, existing_domain=True):
        """Run the script's main() against a fake psycopg connection."""
        module = _load_script()
        cursor._has_domain = existing_domain
        with patch.object(module, "psycopg") as mock_psycopg, \
             patch.object(module, "_parse_arg", return_value=None), \
             patch.object(module, "_parse_arg_multi", return_value=[]):
            fake_pg = MagicMock()
            fake_pg.cursor.return_value = cursor
            mock_psycopg.connect.return_value = fake_pg
            original_argv = sys.argv
            sys.argv = ["load_reasons_db.py", str(db_file), "test-domain"]
            try:
                module.main()
            finally:
                sys.argv = original_argv
        return cursor

    def _import_once(self, existing_domain=True):
        """Full import run against a fake connection; returns the fake cursor."""
        with tempfile.TemporaryDirectory() as tmp:
            db_file = _make_source_db(
                Path(tmp),
                nodes=[("b1", "Belief one", "IN"), ("b2", "Belief two", "OUT")],
                justifications=[("b1", "SL", '["b2"]', "[]")],
                nogoods=[("ng-001", '["b1", "b2"]')],
            )
            cursor = _FakeCursor()
            return self._run_import(cursor, db_file, existing_domain=existing_domain)

    def _propagation_log_inserts(self, cursor):
        return [(sql, params) for sql, params in cursor.executed
                if sql.startswith("INSERT INTO rms_propagation_log")]

    def test_no_delete_from_propagation_log(self):
        """Re-import into an existing domain must not wipe rms_propagation_log."""
        cursor = self._import_once(existing_domain=True)
        deletes = [sql for sql, _ in cursor.executed if sql.strip().startswith("DELETE FROM")]
        self.assertTrue(deletes, "expected the script to clear RMS node data")
        for sql in deletes:
            self.assertNotIn(
                "rms_propagation_log", sql,
                "import must not delete from rms_propagation_log",
            )

    def test_import_logs_provenance_entry(self):
        """The import must be recorded in rms_propagation_log as IMPORT."""
        cursor = self._import_once(existing_domain=True)
        inserts = self._propagation_log_inserts(cursor)
        self.assertEqual(len(inserts), 1, "expected exactly one propagation-log entry")
        sql, params = inserts[0]
        self.assertIn("domain_id", sql)
        self.assertIn("timestamp", sql)
        self.assertIn("action", sql)
        self.assertIn("target", sql)
        self.assertIn("value", sql)
        domain_id, timestamp, action, target, value = params
        self.assertEqual(action, "IMPORT")
        self.assertEqual(target, "bulk_import")
        self.assertTrue(timestamp)  # ISO-8601 UTC timestamp recorded
        payload = json.loads(value)
        self.assertEqual(payload["nodes"], 2)
        self.assertEqual(payload["justifications"], 1)
        self.assertEqual(payload["nogoods"], 1)

    def test_import_provenance_entry_also_for_new_domain(self):
        """Even a first import into a new domain records the provenance entry."""
        cursor = self._import_once(existing_domain=False)
        # The domain had to be created, then the import was still logged.
        created = [sql for sql, _ in cursor.executed
                   if sql.startswith("INSERT INTO domains")]
        self.assertEqual(len(created), 1)
        self.assertEqual(len(self._propagation_log_inserts(cursor)), 1)


if __name__ == "__main__":
    unittest.main()
