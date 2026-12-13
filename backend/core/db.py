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


def connect(db_path: Path) -> sqlite3.Connection:
    """Open the database with dict-like rows and foreign keys enforced."""
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


# Columns added after a table was first created. CREATE TABLE IF NOT EXISTS does not add columns to an
# existing table, so init_db adds any that are missing: (table, column, definition).
MIGRATIONS: tuple[tuple[str, str, str], ...] = (
    ("sessions", "clarification_rounds", "INTEGER NOT NULL DEFAULT 0"),
    ("sessions", "as_of", "TEXT"),
)


def init_db(conn: sqlite3.Connection) -> None:
    """Create every table that does not exist yet and add missing columns (safe to call repeatedly)."""
    conn.executescript(SCHEMA_PATH.read_text(encoding="utf-8"))
    for table, column, definition in MIGRATIONS:
        existing = {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}
        if column not in existing:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """All statements inside the block are committed together, or rolled back on error."""
    conn.execute("BEGIN")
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
