"""SQLite schema and small database helpers.

Conventions:
- Money is stored as INTEGER whole rupees (no floating-point drift when summing).
- Timestamps are stored as TEXT 'YYYY-MM-DD HH:MM:SS' in local India time (Asia/Kolkata),
  so string comparison is also chronological comparison.
"""

import sqlite3
from pathlib import Path
from typing import Any

TABLES_IN_DROP_ORDER: tuple[str, ...] = (
    "call_attempts",
    "transactions",
    "loans",
    "customers",
    "agents",
)

SCHEMA_SQL = """
CREATE TABLE agents (
    id          INTEGER PRIMARY KEY,
    name        TEXT NOT NULL,
    team        TEXT NOT NULL
);

CREATE TABLE customers (
    id                       INTEGER PRIMARY KEY,
    name                     TEXT NOT NULL,
    phone                    TEXT NOT NULL,
    city                     TEXT NOT NULL,
    callback_requested_at    TEXT,          -- when the borrower asked us to call back (NULL = never)
    preferred_callback_time  TEXT           -- 'HH:MM' local time the borrower asked for
);

CREATE TABLE loans (
    id           INTEGER PRIMARY KEY,
    customer_id  INTEGER NOT NULL REFERENCES customers(id),
    principal    INTEGER NOT NULL,
    outstanding  INTEGER NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('ACTIVE', 'SETTLED', 'CLOSED')),
    disbursed_on TEXT NOT NULL
);

CREATE TABLE transactions (
    id          INTEGER PRIMARY KEY,
    loan_id     INTEGER NOT NULL REFERENCES loans(id),
    agent_id    INTEGER NOT NULL REFERENCES agents(id),
    amount      INTEGER NOT NULL,
    status      TEXT NOT NULL CHECK (status IN ('SUCCESS', 'REVERSED', 'CANCELLED', 'PENDING')),
    created_at  TEXT NOT NULL
);

CREATE TABLE call_attempts (
    id            INTEGER PRIMARY KEY,
    customer_id   INTEGER NOT NULL REFERENCES customers(id),
    agent_id      INTEGER NOT NULL REFERENCES agents(id),
    attempted_at  TEXT NOT NULL,
    outcome       TEXT NOT NULL,   -- CONNECTED / NO_ANSWER / BUSY / SWITCHED_OFF / DIALED / BLOCKED
    reason_code   TEXT NOT NULL
);

CREATE INDEX idx_transactions_created_at ON transactions(created_at);
CREATE INDEX idx_call_attempts_customer ON call_attempts(customer_id);
"""


def connect(db_path: Path) -> sqlite3.Connection:
    """Open a connection whose rows behave like dictionaries (row["name"])."""
    connection = sqlite3.connect(db_path)
    connection.row_factory = sqlite3.Row
    connection.execute("PRAGMA foreign_keys = ON")
    return connection


def recreate_schema(connection: sqlite3.Connection) -> None:
    """Drop every table and create the schema from scratch (used by the seed script)."""
    for table in TABLES_IN_DROP_ORDER:
        connection.execute(f"DROP TABLE IF EXISTS {table}")
    connection.executescript(SCHEMA_SQL)


def get_customer(connection: sqlite3.Connection, customer_id: int) -> dict[str, Any] | None:
    """Return one customer as a plain dict, or None if the id does not exist."""
    row = connection.execute("SELECT * FROM customers WHERE id = ?", (customer_id,)).fetchone()
    return dict(row) if row is not None else None


def get_active_loan(connection: sqlite3.Connection, customer_id: int) -> dict[str, Any] | None:
    """Return the customer's first ACTIVE loan, or None."""
    row = connection.execute(
        "SELECT * FROM loans WHERE customer_id = ? AND status = 'ACTIVE' ORDER BY id LIMIT 1",
        (customer_id,),
    ).fetchone()
    return dict(row) if row is not None else None
