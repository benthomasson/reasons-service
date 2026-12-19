"""Why did c show OUT in the previous full run but IN here? Re-run exact test-5 scenario including the nogood."""
import sqlite3
import tempfile
from unittest.mock import patch
from uuid import UUID
from pathlib import Path

FAKE_DOMAIN_ID = UUID("00000000-0000-0000-0000-000000000001")

from reasons_lib.storage import Storage
from reasons_lib.network import Network, Justification

tmp = Path(tempfile.mkdtemp())
db = tmp / str(FAKE_DOMAIN_ID) / "reasons.db"
db.parent.mkdir(parents=True)
store = Storage(str(db))
net = Network()
net.add_node("b1", "Belief one")
net.add_node("ghost", "Doomed")
net.add_node("c", "Conclusion")
net.add_justification("c", Justification("SL", ["b1", "ghost"], []))
net.add_nogood(["b1", "ghost"])
store.save(net)
store.close()
print("before delete, c =", net.nodes["c"].truth_value)
print("nogoods:", net.nogoods)

conn = sqlite3.connect(str(db))
print("rows before:", conn.execute("SELECT id, nodes_json FROM nogoods").fetchall())
conn.execute("DELETE FROM nodes WHERE id = 'ghost'")
conn.commit()
conn.close()

with patch("reasons_service.rms.api.settings") as mock_settings:
    mock_settings.db_backend = "sqlite"
    mock_settings.data_dir = tmp
    from reasons_service.rms.api import remove_orphaned_references, show_node

    print("prune:", remove_orphaned_references(FAKE_DOMAIN_ID))

    detail = show_node(FAKE_DOMAIN_ID, "c")
    print("after prune, c =", detail["truth_value"])
    print("justifications:", detail["justifications"])

    conn = sqlite3.connect(str(db))
    print("nogoods after:", conn.execute("SELECT id, nodes_json FROM nogoods").fetchall())
    print("nodes after:", conn.execute("SELECT id, truth_value FROM nodes").fetchall())
    conn.close()
