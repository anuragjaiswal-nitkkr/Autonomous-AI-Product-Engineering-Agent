"""Sessions, messages and turns.

    POST /sessions                          create a request session (any role)
    GET  /sessions                          the sessions this user may view
    GET  /sessions/{id}                     one session: messages, FSM path, active turn
    POST /sessions/{id}/messages            start ONE agent turn -> 202 + turn_id (runs in the background)
    GET  /sessions/{id}/turns/{turn_id}     poll a turn: queued / running / done / failed
    GET  /sessions/{id}/evidence            the bug agent's tool calls + verified report (the Evidence tab)
    GET  /sessions/{id}/patches             the bug agent's patch attempts + escalation report (PR diff tab)
"""

from typing import Any

from fastapi import APIRouter, BackgroundTasks

from backend.agents import journal
from backend.agents.bug_agent import set_session_as_of
from backend.api import turns
from backend.api.dependencies import (
    SESSION_SQL, Conn, CurrentUser, Svc, can_view_session, load_session, require_llm, visible_session)
from backend.api.errors import ApiError
from backend.api.schemas import (
    EvidenceOut, LabelOut, MessageIn, PatchesOut, SessionCreate, SessionDetail, SessionOut, TurnAccepted, TurnOut)
from backend.core import audit, db
from backend.core.rbac import require_permission
from backend.engine import fsm, memory
from backend.engine.classifier import classification_history
from backend.engine.orchestrator import create_session, may_post, post_action

router = APIRouter(tags=["sessions"])


def session_out(row: dict[str, Any]) -> SessionOut:
    return SessionOut(**{field: row[field] for field in SessionOut.model_fields})


@router.post("/sessions", response_model=SessionOut, status_code=201)
def create(body: SessionCreate, conn: Conn, user: CurrentUser) -> SessionOut:
    session_id = create_session(conn, user, body.title)          # RBAC create_request + audit
    if body.as_of is not None:
        set_session_as_of(conn, session_id, body.as_of, user.username)
    return session_out(load_session(conn, session_id))


@router.get("/sessions", response_model=list[SessionOut])
def list_sessions(conn: Conn, user: CurrentUser) -> list[SessionOut]:
    rows = db.fetch_all(conn, f"{SESSION_SQL} ORDER BY s.id DESC")
    return [session_out(row) for row in rows if can_view_session(user, row)]


@router.get("/sessions/{session_id}", response_model=SessionDetail)
def get_session(session_id: int, conn: Conn, user: CurrentUser) -> SessionDetail:
    session = visible_session(conn, user, session_id)
    return SessionDetail(**session_out(session).model_dump(),
                         messages=memory.get_messages(conn, session_id),
                         fsm_path=fsm.fsm_path(conn, session_id),
                         labels=[LabelOut(label=h["label"], confidence=h["confidence"], rationale=h["rationale"],
                                          previous_label=(h["evidence"] or {}).get("previous_label"))
                                 for h in classification_history(conn, session_id)],
                         active_turn_id=turns.active_turn_id(conn, session_id))


@router.post("/sessions/{session_id}/messages", response_model=TurnAccepted, status_code=202)
def post_message(session_id: int, body: MessageIn, background: BackgroundTasks, conn: Conn,
                 user: CurrentUser, services: Svc) -> TurnAccepted:
    session = load_session(conn, session_id)
    # the orchestrator's own rules, checked BEFORE queueing so a forbidden user gets 403, not a failed turn
    require_permission(conn, user, post_action(session["fsm_state"]), session_id)
    if not may_post(session, user):
        audit.log_event(conn, "permission_denied", actor=user.username, session_id=session_id,
                        payload={"action": "post_to_other_users_session"})
        raise ApiError(403, "forbidden", "only the session owner or an admin may post here "
                                         "(PRD sessions accept any role after classification)")
    provider = require_llm(services)                            # no LLM configured -> 503
    turn_id = turns.create_turn(conn, session_id, user, "message", provider.mode)   # busy -> 409
    # The text goes to the background task in memory. The input guardrail runs first inside the
    # orchestrator: a blocked message is stored only as a placeholder and makes no LLM call.
    background.add_task(turns.run_message_turn, services, turn_id, session_id, user, body.text)
    return turns.accepted(turn_id, session_id, provider.mode)


@router.get("/sessions/{session_id}/evidence", response_model=EvidenceOut)
def get_evidence(session_id: int, conn: Conn, user: CurrentUser) -> EvidenceOut:
    """The bug agent's tool calls, outputs, verified report and the RAG docs: the Streamlit Evidence tab."""
    visible_session(conn, user, session_id)
    return EvidenceOut(session_id=session_id, **journal.evidence_view(conn, session_id))


@router.get("/sessions/{session_id}/patches", response_model=PatchesOut)
def get_patches(session_id: int, conn: Conn, user: CurrentUser) -> PatchesOut:
    """Every patch attempt (hypothesis, diff, test result) and the escalation report: the PR diff tab."""
    visible_session(conn, user, session_id)
    return PatchesOut(session_id=session_id, **journal.patches_view(conn, session_id))


@router.get("/sessions/{session_id}/turns/{turn_id}", response_model=TurnOut)
def get_turn(session_id: int, turn_id: int, conn: Conn, user: CurrentUser) -> TurnOut:
    visible_session(conn, user, session_id)
    turn = turns.get_turn(conn, turn_id)
    if turn is None or turn["session_id"] != session_id:
        raise ApiError(404, "not_found", f"turn {turn_id} not found in session {session_id}")
    return turns.turn_out(turn)
