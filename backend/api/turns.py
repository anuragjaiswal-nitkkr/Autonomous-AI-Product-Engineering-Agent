"""Long agent turns as FastAPI background tasks, tracked in the `turns` table.

    POST message -> create_turn() saves a 'queued' row -> 202 + turn_id at once
                 -> FastAPI runs run_message_turn() after the response is sent (in a worker thread)
                 -> 'running' -> the orchestrator does the turn -> 'done' or 'failed' (+ result, error)
    client polls GET /sessions/{id}/turns/{turn_id}

Rules:
- ONE active (queued/running) turn per session. Checked here AND enforced by a partial unique index in
  schema.sql, so two requests at the same instant cannot both start one (-> 409).
- Each background turn opens its OWN SQLite connection in its own thread (sqlite3 connections must not
  be shared between threads), and always closes it.
- A turn never crashes the server: any exception is logged on the server, and the turn is saved as
  'failed' with a short, safe message (no stack trace, no secret).
- On startup, turns left queued/running by a crash are marked 'failed' (fail_interrupted_turns).
This is NOT a durable job queue: nothing is retried, and a turn interrupted by a restart must be resent.
"""

import logging
import sqlite3
from collections.abc import Callable
from typing import Any

from backend.agents.bug_agent import AgentResult
from backend.api.dependencies import Services, build_orchestrator
from backend.api.errors import ApiError
from backend.api.schemas import TurnAccepted, TurnOut, TurnOutcome
from backend.core import audit, db
from backend.core.auth import User
from backend.core.llm import LLMClient
from backend.engine.orchestrator import TurnResult

logger = logging.getLogger("backend.api.turns")

NOW_SQL = "strftime('%Y-%m-%dT%H:%M:%SZ', 'now')"
INTERRUPTED = ("interrupted: the server restarted while this turn was in progress. The session state was "
               "kept; send the message again.")
CRASHED = ("internal_error: the turn stopped unexpectedly. The session state was kept; details are in the "
           "server log.")
LLM_FAILED = "llm_unavailable: the AI model could not be reached. The session state was kept; try again later."
REPLAY_HINT = " Replay mode only has recorded answers for the demo scenario messages."


# ------------------------------------------------------------------ the turns table
def active_turn_id(conn: sqlite3.Connection, session_id: int) -> int | None:
    row = conn.execute("SELECT id FROM turns WHERE session_id = ? AND status IN ('queued', 'running')",
                       (session_id,)).fetchone()
    return int(row["id"]) if row else None


def require_idle(conn: sqlite3.Connection, session_id: int) -> None:
    """409 if the session has a turn in progress (also used before approvals/conflict decisions)."""
    turn_id = active_turn_id(conn, session_id)
    if turn_id is not None:
        raise ApiError(409, "session_busy",
                       f"session {session_id} already has a turn in progress (#{turn_id}); wait until it is done")


def create_turn(conn: sqlite3.Connection, session_id: int, user: User, kind: str, llm_mode: str) -> int:
    require_idle(conn, session_id)
    try:
        cursor = conn.execute("INSERT INTO turns (session_id, user_id, kind, llm_mode) VALUES (?, ?, ?, ?)",
                              (session_id, user.id, kind, llm_mode))
    except sqlite3.IntegrityError as error:   # the unique index: another request started one just now
        raise ApiError(409, "session_busy", f"session {session_id} already has a turn in progress") from error
    turn_id = int(cursor.lastrowid)
    audit.log_event(conn, "turn_queued", actor=user.username, session_id=session_id,
                    payload={"turn_id": turn_id, "kind": kind, "llm_mode": llm_mode})
    return turn_id


def accepted(turn_id: int, session_id: int, llm_mode: str) -> TurnAccepted:
    return TurnAccepted(turn_id=turn_id, session_id=session_id, status="queued", llm_mode=llm_mode,
                        poll=f"/sessions/{session_id}/turns/{turn_id}")


def get_turn(conn: sqlite3.Connection, turn_id: int) -> dict[str, Any] | None:
    return db.fetch_one(conn, "SELECT * FROM turns WHERE id = ?", (turn_id,))


def turn_out(row: dict[str, Any]) -> TurnOut:
    result = TurnOutcome.model_validate_json(row["result_json"]) if row["result_json"] else None
    return TurnOut(id=row["id"], session_id=row["session_id"], kind=row["kind"], status=row["status"],
                   llm_mode=row["llm_mode"], result=result, error=row["error"], created_at=row["created_at"],
                   started_at=row["started_at"], finished_at=row["finished_at"])


def fail_interrupted_turns(conn: sqlite3.Connection) -> list[int]:
    """Startup: a queued/running turn now cannot still be running (the process that ran it is gone)."""
    ids = [int(r["id"]) for r in conn.execute("SELECT id FROM turns WHERE status IN ('queued', 'running')")]
    for turn_id in ids:
        conn.execute(f"UPDATE turns SET status = 'failed', error = ?, finished_at = {NOW_SQL} WHERE id = ?",
                     (INTERRUPTED, turn_id))
        audit.log_event(conn, "turn_interrupted", actor="api", payload={"turn_id": turn_id})
    return ids


def _finish(conn: sqlite3.Connection, turn_id: int, outcome: TurnOutcome | None, error: str | None) -> None:
    conn.execute(f"UPDATE turns SET status = ?, result_json = ?, error = ?, finished_at = {NOW_SQL} WHERE id = ?",
                 ("failed" if error else "done", outcome.model_dump_json() if outcome else None, error, turn_id))


# ------------------------------------------------------------------ results -> TurnOutcome
def outcome_from_turn(result: TurnResult, llm_mode: str) -> TurnOutcome:
    """The orchestrator's TurnResult. A paused agent shows up in the trace (step with paused=True)."""
    paused = any(step.get("paused") for step in result.trace)
    approvals = [step["approval_id"] for step in result.trace if step.get("approval_id")]
    error_code = "llm_unavailable" if result.error else ("agent_paused" if paused else None)
    return TurnOutcome(reply=result.reply, fsm_state=result.fsm_state, llm_mode=llm_mode,
                       classification=result.classification, confidence=result.confidence,
                       questions=result.questions, challenges=result.challenges, evidence=result.evidence,
                       blocked=result.blocked, approval_id=approvals[-1] if approvals else None,
                       error_code=error_code)


def outcome_from_agent(result: AgentResult, llm_mode: str) -> TurnOutcome:
    return TurnOutcome(reply=result.message, fsm_state=result.fsm_state, llm_mode=llm_mode,
                       approval_id=result.approval_id, error_code="agent_paused" if result.paused else None)


def error_for(outcome: TurnOutcome) -> str | None:
    """A turn whose LLM failed (or whose agent paused) is saved as FAILED, with the reason."""
    hint = REPLAY_HINT if outcome.llm_mode == "replay" else ""
    if outcome.error_code == "llm_unavailable":
        return LLM_FAILED + hint
    if outcome.error_code == "agent_paused":
        return f"agent_paused: {outcome.reply}{hint}"
    return None


# ------------------------------------------------------------------ the background work
def run_message_turn(services: Services, turn_id: int, session_id: int, user: User, text: str) -> None:
    def work(conn: sqlite3.Connection, llm: LLMClient) -> TurnOutcome:
        result = build_orchestrator(conn, services, llm).handle_message(session_id, user, text)
        return outcome_from_turn(result, services.llm_mode)
    _run(services, turn_id, session_id, text, work)


def run_review_followup(services: Services, turn_id: int, session_id: int) -> None:
    """After a rejected PR: the bug agent re-investigates once, with the reviewer's comment as evidence."""
    def work(conn: sqlite3.Connection, llm: LLMClient) -> TurnOutcome:
        agent = build_orchestrator(conn, services, llm).bug_agent
        assert agent is not None   # build_orchestrator always attaches one
        return outcome_from_agent(agent.run(session_id), services.llm_mode)
    _run(services, turn_id, session_id, "", work)


def _run(services: Services, turn_id: int, session_id: int, text: str,
         work: Callable[[sqlite3.Connection, LLMClient], TurnOutcome]) -> None:
    conn = db.connect(services.settings.app_db_path)   # this turn's own connection, in this thread
    try:
        try:
            conn.execute(f"UPDATE turns SET status = 'running', started_at = {NOW_SQL} WHERE id = ?", (turn_id,))
            if services.llm is None:
                raise RuntimeError("no LLM provider (should have been refused with 503)")
            outcome = work(conn, services.llm.client_for(conn, session_id, text))
            _finish(conn, turn_id, outcome, error_for(outcome))
        except Exception as error:  # noqa: BLE001 - a broken turn must never take the server down
            logger.exception("turn %s failed unexpectedly", turn_id)          # details: server log only
            audit.log_event(conn, "turn_crashed", actor="api", session_id=session_id,
                            payload={"turn_id": turn_id, "error_type": type(error).__name__})
            _finish(conn, turn_id, None, CRASHED)
    finally:
        conn.close()
