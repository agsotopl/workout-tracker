import sqlite3

import pytest

from utils import database as db

from helpers import USER, day, ex_id, log


def test_backup_is_valid_snapshot(db_path, tmp_path):
    with db.connect(db_path, user_id=USER) as conn:
        log(conn, day(0), ex_id(conn, "Leg Press"), [200])
    data = db.backup_to_bytes(db_path)
    out = tmp_path / "b.db"
    out.write_bytes(data)
    ok, msg = db.validate_backup(out)
    assert ok, msg
    with sqlite3.connect(out) as c:
        assert c.execute("SELECT COUNT(*) FROM set_logs").fetchone()[0] == 1


def test_restore_replaces_data_and_keeps_pre_restore_copy(db_path, tmp_path):
    with db.connect(db_path, user_id=USER) as conn:
        log(conn, day(0), ex_id(conn, "Leg Press"), [200])
    snapshot = db.backup_to_bytes(db_path)
    with db.connect(db_path, user_id=USER) as conn:
        log(conn, day(1), ex_id(conn, "Leg Press"), [210])
        log(conn, day(2), ex_id(conn, "Leg Press"), [220])
        assert db.table_counts(conn)["workout_sessions"] == 3

    pre = db.restore_from_bytes(snapshot, db_path, tmp_path / "backups")
    with db.connect(db_path, user_id=USER) as conn:
        assert db.table_counts(conn)["workout_sessions"] == 1
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    with sqlite3.connect(pre) as c:
        assert c.execute("SELECT COUNT(*) FROM workout_sessions").fetchone()[0] == 3


@pytest.mark.parametrize("payload", [b"not a database at all", b""])
def test_restore_rejects_garbage(db_path, tmp_path, payload):
    with db.connect(db_path, user_id=USER) as conn:
        log(conn, day(0), ex_id(conn, "Leg Press"), [200])
    with pytest.raises(ValueError):
        db.restore_from_bytes(payload, db_path, tmp_path / "backups")
    with db.connect(db_path, user_id=USER) as conn:
        assert db.table_counts(conn)["workout_sessions"] == 1
    assert not (tmp_path / "backups").exists()


def test_restore_rejects_foreign_schema(db_path, tmp_path):
    other = tmp_path / "other.db"
    with sqlite3.connect(other) as c:
        c.execute("CREATE TABLE notes(id INTEGER PRIMARY KEY, body TEXT)")
    with pytest.raises(ValueError, match="Missing tables"):
        db.restore_from_bytes(other.read_bytes(), db_path, tmp_path / "backups")


def test_restore_rejects_missing_columns(db_path, tmp_path):
    data = db.backup_to_bytes(db_path)
    broken = tmp_path / "broken.db"
    broken.write_bytes(data)
    with sqlite3.connect(broken) as c:
        c.execute("ALTER TABLE set_logs DROP COLUMN rir")
    ok, msg = db.validate_backup(broken)
    assert not ok and "rir" in msg
