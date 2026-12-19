"""Ad-hoc test runner shim so pytest can be found in .worker-bee/pytestlib."""

import os
import sys

# Match tests/conftest.py expectations: SQLite so no asyncpg/psycopg needed.
os.environ.setdefault("DATABASE_URL", "sqlite+aiosqlite://")
os.environ.setdefault("DATABASE_URL_SYNC", "sqlite://")

sys.path.insert(0, ".worker-bee/pytestlib")

if __name__ == "__main__":
    import pytest

    sys.exit(pytest.main(sys.argv[1:]))
