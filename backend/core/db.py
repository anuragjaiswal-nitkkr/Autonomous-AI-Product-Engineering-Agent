"""SQLite access for the agent's database: plain sqlite3, explicit SQL, no ORM.

The connection is opened in autocommit mode (isolation_level=None): every statement is
saved immediately. Code that needs several statements to succeed together uses
`transaction(conn)`.
"""

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

SCHEMA_PATH: Path = Path(__file__).with_name("schema.sql")


def connect(db_path: Path, check_same_thread: bool = True) -> sqlite3.Connection:
    """Open the database with dict-like rows and foreign keys enforced.

    check_same_thread=False is only for the API: FastAPI may open a request's connection in one worker
    thread and use it in another. The connection is still used by one request at a time.
    """
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, isolation_level=None, check_same_thread=check_same_thread)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


# Columns added after a table was first created. CREATE TABLE IF NOT EXISTS does not add columns to an
# existing table, so init_db adds any that are missing: (table, column, definition).
MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("sessions", "clarification_rounds", "INTEGER NOT NULL DEFAULT 0"),
    ("sessions", "as_of", "TEXT"),
    ("prd_conflicts", "existing_status", "TEXT NOT NULL DEFAULT 'agreed'"),   # older conflicts: always agreed items
)


# Tables whose CHECK rules changed after they were first created. SQLite cannot ALTER a CHECK, so such a
# table is rebuilt (see rebuild_if_outdated). prd_items gained the status 'disputed' in v1-demo, approvals the
# status 'superseded' in v2.
REBUILD_IF_OUTDATED: tuple[str, ...] = ("prd_items", "approvals")


def init_db(conn: sqlite3.Connection) -> None:
    """Create every table that does not exist yet, add missing columns, and rebuild tables whose CHECK
    rules are outdated. Safe to call repeatedly: each step does nothing when the table is already current."""
    schema = SCHEMA_PATH.read_text(encoding="utf-8")
    conn.executescript(schema)
    for table, column, definition in MIGRATIONS:
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")
    for table in REBUILD_IF_OUTDATED:
        rebuild_if_outdated(conn, table, schema)


def _table_body(conn: sqlite3.Connection, table: str) -> str:
    """The column/constraint part of a table's CREATE TABLE text, whitespace-normalised.

    Only the part from the first "(" is compared: after ALTER TABLE ... RENAME, SQLite stores the name
    in quotes ("prd_items"), which must not count as a difference.
    """
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()
    if row is None:
        return ""
    sql: str = row["sql"]
    return " ".join(sql[sql.index("("):].split())


def rebuild_if_outdated(conn: sqlite3.Connection, table: str, schema: str) -> bool:
    """If `table` was created from an older CREATE TABLE than the one in schema.sql, rebuild it keeping
    every row (SQLite's documented recipe: create new, copy, drop old, rename). Returns True if rebuilt.

    Everything runs in one transaction, so a failure leaves the old table untouched.
    """
    reference = sqlite3.connect(":memory:")      # what the table looks like when created from schema.sql
    reference.row_factory = sqlite3.Row
    reference.executescript(schema)
    wanted = _table_body(reference, table)
    reference.close()
    current = _table_body(conn, table)
    if not wanted or not current or current == wanted:
        return False                             # missing or already current: nothing to do (safe to run twice)

    columns = ", ".join(row["name"] for row in conn.execute(f"PRAGMA table_info({table})"))
    new_table = f"{table}_rebuild"
    with transaction(conn):
        conn.execute(f"CREATE TABLE {new_table} {wanted}")
        conn.execute(f"INSERT INTO {new_table} ({columns}) SELECT {columns} FROM {table}")
        old_rows = conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
        new_rows = conn.execute(f"SELECT COUNT(*) FROM {new_table}").fetchone()[0]
        if old_rows != new_rows:                 # never expected; the transaction is rolled back
            raise sqlite3.DatabaseError(f"rebuild of {table} copied {new_rows} of {old_rows} rows")
        conn.execute(f"DROP TABLE {table}")
        conn.execute(f"ALTER TABLE {new_table} RENAME TO {table}")
    return True


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """All statements inside the block are committed together, or rolled back on error.

    IMMEDIATE takes the write lock at once, so a check made inside the block cannot become outdated before
    the write that depends on it (e.g. two people approving at the same moment).
    """
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def insert(conn: sqlite3.Connection, table: str, values: dict[str, Any]) -> int:
    """INSERT one row from a dict and return its new id.

    `table` and the column names come from our own code, never from user input.
    """
    columns = ", ".join(values)
    placeholders = ", ".join("?" for _ in values)
    cursor = conn.execute(
        f"INSERT INTO {table} ({columns}) VALUES ({placeholders})", tuple(values.values())
    )
    return int(cursor.lastrowid)


def fetch_one(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> dict[str, Any] | None:
    row = conn.execute(sql, params).fetchone()
    return dict(row) if row is not None else None


def fetch_all(conn: sqlite3.Connection, sql: str, params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
    return [dict(row) for row in conn.execute(sql, params).fetchall()]
