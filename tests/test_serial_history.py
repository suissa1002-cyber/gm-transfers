"""מסלול יחידה סידורית — על מאגר זמני, בלי רשת."""
import os
import sys
import tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
os.environ.pop("DATABASE_URL", None)
os.environ["TRANSFERS_DB_PATH"] = os.path.join(tempfile.mkdtemp(), "t.db")
import db  # noqa: E402
assert not db._USE_PG and "tmp" in db.cfg.SQLITE_PATH.lower() or db.cfg.SQLITE_PATH.startswith("/var/folders")
db.init_db()
with db._conn() as c:
    k = c.cursor()
    for op, a, b, t, s in (("1", 3, 2, "2026-10-21T10:00", "received"), ("2", 2, 4, "2026-12-01T10:00", "in_transit")):
        k.execute("INSERT INTO transfers (op_id,from_branch_id,to_branch_id,created_at,status,total_units) VALUES (?,?,?,?,?,1)", (op, a, b, t, s))
        k.execute("INSERT INTO transfer_items (op_id,name,serial,received) VALUES (?,?,?,?)", (op, "X", "867173080779603", 1 if op == "1" else 0))
h = db.serial_history("867173080779603")
assert [t["op_id"] for t in h["transfers"]] == ["2", "1"] and h["scans"] == []
db.receive_scan(4, "867173080779603", None, "דנה", "scanner")
h = db.serial_history(" 867173080779603 ")
assert h["transfers"][0]["received"] == 1 and h["transfers"][0]["received_by"] == "דנה" and h["scans"][0]["matched"] == 1, h
assert db.serial_history("8671")["transfers"] == [] and db.serial_history("999999999")["transfers"] == []
print("serial history: all pass")
