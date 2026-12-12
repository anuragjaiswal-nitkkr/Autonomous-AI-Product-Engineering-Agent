import json
import sqlite3

import pytest

from backend.core import audit, db
from backend.core.faults import FaultInjector
from backend.core.resilience import DatabaseUnavailable, call_with_db_retry, run_tool

EXPECTED_TABLES = {
    "users", "sessions", "messages", "classification_history", "tickets", "ticket_events",
    "prd_versions", "prd_items", "prd_conflicts", "approvals", "feedback", "notifications",
    "knowledge_docs", "audit_logs", "llm_cache",
}


def _event_types(conn: sqlite3.Connection) -> list[str]:
    return [row["event_type"] for row in conn.execute("SELECT event_type FROM audit_logs ORDER BY id")]


def test_schema_creates_all_tables(conn: sqlite3.Connection) -> None:
    tables = {row["name"] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert EXPECTED_TABLES <= tables


def test_init_db_is_idempotent(conn: sqlite3.Connection) -> None:
    db.insert(conn, "users", {"username": "u1", "role": "admin", "password_hash": "x"})
    db.init_db(conn)
    assert db.fetch_one(conn, "SELECT COUNT(*) AS n FROM users")["n"] == 1


def test_foreign_keys_are_enforced(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        db.insert(conn, "messages", {"session_id": 999, "role": "user", "content": "hello"})


def test_check_constraints_reject_bad_values(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        db.insert(conn, "tickets", {"type": "not_a_type", "title": "x"})
    with pytest.raises(sqlite3.IntegrityError):
        db.insert(conn, "users", {"username": "x", "role": "superuser", "password_hash": "x"})


def test_session_message_roundtrip_with_defaults(conn: sqlite3.Connection) -> None:
    user_id = db.insert(conn, "users", {"username": "u1", "role": "ops_user", "password_hash": "x"})
    session_id = db.insert(conn, "sessions", {"user_id": user_id, "title": "Dashboard mismatch"})
    db.insert(conn, "messages", {"session_id": session_id, "role": "user", "content": "numbers wrong"})

    session = db.fetch_one(conn, "SELECT * FROM sessions WHERE id = ?", (session_id,))
    assert session["fsm_state"] == "NEW"
    assert session["created_at"].endswith("Z")
    assert len(db.fetch_all(conn, "SELECT * FROM messages WHERE session_id = ?", (session_id,))) == 1


def test_transaction_rolls_back_on_error(conn: sqlite3.Connection) -> None:
    with pytest.raises(sqlite3.IntegrityError):
        with db.transaction(conn):
            db.insert(conn, "users", {"username": "a", "role": "admin", "password_hash": "x"})
            db.insert(conn, "users", {"username": "a", "role": "admin", "password_hash": "x"})  # duplicate
    assert db.fetch_one(conn, "SELECT COUNT(*) AS n FROM users")["n"] == 0


def test_audit_log_event_writes_row(conn: sqlite3.Connection) -> None:
    row_id = audit.log_event(conn, "llm_call", actor="tester", model="m", tokens_in=10, tokens_out=5,
                             latency_ms=12.5, est_cost_usd=0.0001, payload={"k": "v"})
    row = audit.recent_events(conn, 1)[0]
    assert row["id"] == row_id
    assert row["event_type"] == "llm_call" and row["actor"] == "tester"
    assert row["tokens_in"] == 10 and row["latency_ms"] == 12.5
    assert json.loads(row["payload_json"]) == {"k": "v"}


def test_audit_failure_never_crashes_caller(conn: sqlite3.Connection, caplog: pytest.LogCaptureFixture) -> None:
    conn.close()
    assert audit.log_event(conn, "anything") is None
    assert "AUDIT WRITE FAILED" in caplog.text


def test_fault_injector_parses_spec() -> None:
    faults = FaultInjector("llm_timeout, db_error:2")
    assert faults.active() == {"llm_timeout": None, "db_error": 2}
    assert faults.should_fire("db_error") and faults.should_fire("db_error")
    assert not faults.should_fire("db_error")          # used up after 2
    assert faults.should_fire("llm_timeout") and faults.should_fire("llm_timeout")  # forever
    with pytest.raises(ValueError):
        FaultInjector("not_a_fault")


def test_db_error_fault_is_retried_and_recovers(conn: sqlite3.Connection) -> None:
    faults = FaultInjector("db_error:1")
    sleeps: list[float] = []

    result = call_with_db_retry(
        conn, lambda: db.insert(conn, "users", {"username": "a", "role": "admin", "password_hash": "x"}),
        faults, sleep=sleeps.append)

    assert result == 1
    assert len(sleeps) == 1
    assert _event_types(conn) == ["fault_detected", "fault_recovered"]


def test_persistent_db_error_raises_clear_error(conn: sqlite3.Connection) -> None:
    with pytest.raises(DatabaseUnavailable, match="after 3 attempts"):
        call_with_db_retry(conn, lambda: None, FaultInjector("db_error"), sleep=lambda _: None)
    assert _event_types(conn).count("fault_detected") == 3
    assert _event_types(conn)[-1] == "fault_unrecovered"


def test_tool_error_becomes_clear_result(conn: sqlite3.Connection) -> None:
    injected = run_tool(conn, "read_log", lambda: "ok", faults=FaultInjector("tool_error:1"))
    real = run_tool(conn, "divide", lambda: 1 / 0)
    healthy = run_tool(conn, "read_log", lambda path: f"read {path}", {"path": "x.log"})

    assert injected.ok is False and "injected fault" in injected.error
    assert real.ok is False and "ZeroDivisionError" in real.error
    assert healthy.ok is True and healthy.output == "read x.log"
    assert _event_types(conn) == ["tool_error", "tool_error", "tool_call"]
