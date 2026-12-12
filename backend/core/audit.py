"""The audit trail. Every important event goes through `log_event`.

Rule: auditing must never crash the caller. If the audit row cannot be written,
the failure is reported through Python logging (stderr) instead of being swallowed.
"""

import json
import logging
import sqlite3
from typing import Any

logger = logging.getLogger("backend.audit")


def log_event(
    conn: sqlite3.Connection | None,
    event_type: str,
    *,
    actor: str = "system",
    session_id: int | None = None,
    fsm_from: str | None = None,
    fsm_to: str | None = None,
    tool_name: str | None = None,
    model: str | None = None,
    tokens_in: int | None = None,
    tokens_out: int | None = None,
    latency_ms: float | None = None,
    est_cost_usd: float | None = None,
    payload: dict[str, Any] | None = None,
) -> int | None:
    """Write one audit_logs row. Returns its id, or None if there is no DB / the write failed."""
    if conn is None:
        return None
    try:
        cursor = conn.execute(
            """
            INSERT INTO audit_logs (session_id, actor, event_type, fsm_from, fsm_to, tool_name, model,
                                    tokens_in, tokens_out, latency_ms, est_cost_usd, payload_json)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                session_id, actor, event_type, fsm_from, fsm_to, tool_name, model,
                tokens_in, tokens_out, latency_ms, est_cost_usd,
                json.dumps(payload, default=str, sort_keys=True) if payload is not None else None,
            ),
        )
        return int(cursor.lastrowid)
    except sqlite3.Error as error:
        logger.error("AUDIT WRITE FAILED event=%s actor=%s error=%s payload=%s", event_type, actor, error, payload)
        return None


def recent_events(conn: sqlite3.Connection, limit: int = 10) -> list[dict[str, Any]]:
    """The newest `limit` audit rows, newest first."""
    rows = conn.execute("SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
    return [dict(row) for row in rows]
