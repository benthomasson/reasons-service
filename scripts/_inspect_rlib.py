"""Verify reviewed_at / last_reviewed behavior for rlib.list_nodes."""

import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import reasons.api as rlib

tmp = Path(tempfile.mkdtemp())
db = str(tmp / "reasons.db")
rlib.init_db(db_path=db, force=True)

rlib.add_node("x:one", "One", db_path=db)
rlib.add_node("x:two", "Two", sl="x:one", db_path=db)

# Try to set reviewed_at directly through Storage
from reasons.storage import Storage

store = Storage(db)
net = store.load()
print("node attrs:", [a for a in dir(net.nodes["x:one"]) if not a.startswith("_")])
net.nodes["x:one"].reviewed_at = datetime.now(timezone.utc).isoformat()
store.save(net)
store.close()

print("\n== all nodes ==")
for n in rlib.list_nodes(db_path=db)["nodes"]:
    print(n["id"], n["truth_value"], "last_reviewed:", repr(n["last_reviewed"]))

print("\n== never_reviewed ==")
print([n["id"] for n in rlib.list_nodes(never_reviewed=True, db_path=db)["nodes"]])

print("\n== not_reviewed_since=30 (days) ==")
print([n["id"] for n in rlib.list_nodes(not_reviewed_since=30, db_path=db)["nodes"]])
