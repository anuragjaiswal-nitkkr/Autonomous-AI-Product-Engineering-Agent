"""The bug agent's memory in SQLite: steps, patch attempts, reports. Everything needed to resume."""

import json
import sqlite3
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class Step:
    step: int
    thought: str
    tool: str
    args: dict[str, Any]
    ok: bool
    output: str


@dataclass(frozen=True)
class Attempt:
    attempt: int
    hypothesis: str
    wrong_assumption: str | None
    diff: str
    tests_passed: bool
    test_summary: str
    test_output: str


def record_step(conn: sqlite3.Connection, session_id: int, round_number: int, step: Step) -> None:
    conn.execute(
        "INSERT INTO agent_steps (session_id, round, step, thought, tool, args_json, ok, output) "
        "VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
        (session_id, round_number, step.step, step.thought, step.tool, json.dumps(step.args, default=str),
         int(step.ok), step.output))


def load_steps(conn: sqlite3.Connection, session_id: int, round_number: int) -> list[Step]:
    rows = conn.execute("SELECT * FROM agent_steps WHERE session_id = ? AND round = ? ORDER BY step",
                        (session_id, round_number)).fetchall()
    return [Step(r["step"], r["thought"], r["tool"], json.loads(r["args_json"]), bool(r["ok"]), r["output"])
            for r in rows]


def record_attempt(conn: sqlite3.Connection, session_id: int, round_number: int, attempt: Attempt) -> None:
    conn.execute(
        "INSERT INTO patch_attempts (session_id, round, attempt, hypothesis, wrong_assumption, diff, "
        "tests_passed, test_summary, test_output) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (session_id, round_number, attempt.attempt, attempt.hypothesis, attempt.wrong_assumption, attempt.diff,
         int(attempt.tests_passed), attempt.test_summary, attempt.test_output))


def load_attempts(conn: sqlite3.Connection, session_id: int, round_number: int | None = None) -> list[Attempt]:
    query = "SELECT * FROM patch_attempts WHERE session_id = ?"
    params: list[Any] = [session_id]
    if round_number is not None:
        query += " AND round = ?"
        params.append(round_number)
    rows = conn.execute(query + " ORDER BY id", params).fetchall()
    return [Attempt(r["attempt"], r["hypothesis"], r["wrong_assumption"], r["diff"], bool(r["tests_passed"]),
                    r["test_summary"], r["test_output"]) for r in rows]


def save_report(conn: sqlite3.Connection, session_id: int, kind: str, report: dict[str, Any]) -> int:
    cursor = conn.execute("INSERT INTO agent_reports (session_id, kind, report_json) VALUES (?, ?, ?)",
                          (session_id, kind, json.dumps(report, default=str)))
    return int(cursor.lastrowid)


def latest_report(conn: sqlite3.Connection, session_id: int, kind: str) -> dict[str, Any] | None:
    row = conn.execute("SELECT report_json FROM agent_reports WHERE session_id = ? AND kind = ? "
                       "ORDER BY id DESC LIMIT 1", (session_id, kind)).fetchone()
    return json.loads(row["report_json"]) if row else None


def session_tokens(conn: sqlite3.Connection, session_id: int) -> int:
    """All LLM tokens (in + out) spent on this session so far, from the audit log."""
    row = conn.execute("SELECT COALESCE(SUM(tokens_in), 0) + COALESCE(SUM(tokens_out), 0) FROM audit_logs "
                       "WHERE event_type = 'llm_call' AND session_id = ?", (session_id,)).fetchone()
    return int(row[0])


def review_round(conn: sqlite3.Connection, session_id: int) -> int:
    """0 = first investigation; 1 = after a rejected pull request (one more try)."""
    row = conn.execute("SELECT value FROM session_facts WHERE session_id = ? AND key = 'review_round'",
                       (session_id,)).fetchone()
    return int(row["value"]) if row else 0
