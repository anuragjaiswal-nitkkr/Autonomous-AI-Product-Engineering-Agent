"""The v2 migration for databases created before v1-demo (prd_items without the 'disputed' status).

SQLite cannot change a CHECK rule, so init_db rebuilds the table. It must keep every row and be safe to
run twice.
"""

import sqlite3
from pathlib import Path

import pytest

from backend.core import db

# prd_items exactly as Stage 2 created it (copied from an old runtime/app.db)
OLD_PRD_ITEMS = """CREATE TABLE prd_items (
    id            INTEGER PRIMARY KEY,
    session_id    INTEGER NOT NULL REFERENCES sessions(id),
    item_key      TEXT NOT NULL,
    text          TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'proposed' CHECK (status IN ('proposed', 'agreed', 'superseded')),
    source_user   TEXT NOT NULL,
    version_added INTEGER NOT NULL
)"""


def old_database(path: Path) -> sqlite3.Connection:
    conn = db.connect(path)
    conn.execute(OLD_PRD_ITEMS)
    conn.executescript(db.SCHEMA_PATH.read_text(encoding="utf-8"))   # the other tables (prd_items is skipped)
    conn.execute("INSERT INTO users (username, role, password_hash) VALUES ('ops_user', 'ops_user', 'x')")
    conn.execute("INSERT INTO sessions (user_id, title) VALUES (1, 'old session')")
    for key, status in (("R1", "agreed"), ("R2", "proposed"), ("R3", "superseded")):
        conn.execute("INSERT INTO prd_items (session_id, item_key, text, status, source_user, version_added) "
                     "VALUES (1, ?, ?, ?, 'ops_user', 1)", (key, f"requirement {key}", status))
    return conn


def rows(conn: sqlite3.Connection) -> list[tuple]:
    return [tuple(r) for r in conn.execute("SELECT * FROM prd_items ORDER BY id")]


def test_old_prd_items_is_rebuilt_keeping_every_row_and_running_twice_is_safe(tmp_path: Path) -> None:
    conn = old_database(tmp_path / "old.db")
    before = rows(conn)
    with pytest.raises(sqlite3.IntegrityError):    # the old rule rejects the v1-demo status
        conn.execute("UPDATE prd_items SET status = 'disputed' WHERE id = 1")

    db.init_db(conn)
    assert rows(conn) == before                    # same row count, same values, same ids
    sql_after_first = conn.execute("SELECT sql FROM sqlite_master WHERE name = 'prd_items'").fetchone()[0]
    assert "'disputed'" in sql_after_first

    db.init_db(conn)                               # second run: nothing to do
    assert rows(conn) == before
    assert conn.execute("SELECT sql FROM sqlite_master WHERE name = 'prd_items'").fetchone()[0] == sql_after_first
    assert db.rebuild_if_outdated(conn, "prd_items", db.SCHEMA_PATH.read_text(encoding="utf-8")) is False

    conn.execute("UPDATE prd_items SET status = 'disputed' WHERE id = 1")   # the new rule works
    assert conn.execute("SELECT name FROM sqlite_master WHERE name = 'prd_items_rebuild'").fetchone() is None
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()


def test_a_current_database_is_not_rebuilt(tmp_path: Path) -> None:
    conn = db.connect(tmp_path / "new.db")
    db.init_db(conn)
    assert db.rebuild_if_outdated(conn, "prd_items", db.SCHEMA_PATH.read_text(encoding="utf-8")) is False
    conn.close()


def test_old_approvals_accept_superseded_after_the_migration_and_keep_every_row(tmp_path: Path) -> None:
    schema = db.SCHEMA_PATH.read_text(encoding="utf-8")
    old_schema = schema.replace("'rejected', 'superseded')", "'rejected')").replace(
        "    resolved_by     TEXT,\n", "    resolved_by     TEXT\n")
    old_schema = "\n".join(line for line in old_schema.splitlines() if "existing_status" not in line)
    conn = db.connect(tmp_path / "old.db")
    conn.executescript(old_schema)                 # approvals and prd_conflicts as they were in v2-stage-3
    conn.execute("INSERT INTO users (username, role, password_hash) VALUES ('ops_user', 'ops_user', 'x')")
    conn.execute("INSERT INTO sessions (user_id, title) VALUES (1, 'old session')")
    for status in ("pending", "approved", "rejected"):
        conn.execute("INSERT INTO approvals (session_id, kind, payload_json, requested_by, status, comment) "
                     "VALUES (1, 'prd', '{\"version\": 1}', 'pm_agent', ?, 'note')", (status,))
    conn.execute("INSERT INTO prd_conflicts (session_id, item_key, existing_text, existing_source, new_text, new_source) "
                 "VALUES (1, 'R2', 'a', 'ops_user', 'b', 'admin')")
    before = [tuple(r) for r in conn.execute("SELECT * FROM approvals ORDER BY id")]
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE approvals SET status = 'superseded' WHERE id = 1")

    for _run in range(2):                          # safe to run twice
        db.init_db(conn)
        assert [tuple(r) for r in conn.execute("SELECT * FROM approvals ORDER BY id")] == before
    conn.execute("UPDATE approvals SET status = 'superseded' WHERE id = 1")
    # before this change only agreed items could be in a conflict
    assert conn.execute("SELECT existing_status FROM prd_conflicts").fetchone()[0] == "agreed"
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    conn.close()
