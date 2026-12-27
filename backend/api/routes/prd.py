"""PRDs and stakeholder conflicts.

    GET  /sessions/{id}/prd             every PRD version, every requirement item (history kept), conflicts
    POST /prd-conflicts/{id}/resolve    keep_existing / take_new / merge (pm_stakeholder, admin)
"""

import json

from fastapi import APIRouter

from backend.agents.pm_agent import resolve_conflict
from backend.api import turns
from backend.api.dependencies import Conn, CurrentUser, visible_session
from backend.api.errors import ApiError
from backend.api.schemas import DecisionOut, PrdOut, PrdVersionOut, ResolveIn
from backend.core import db

router = APIRouter(tags=["prd"])


@router.get("/sessions/{session_id}/prd", response_model=PrdOut)
def get_prd(session_id: int, conn: Conn, user: CurrentUser) -> PrdOut:
    visible_session(conn, user, session_id)
    versions = [PrdVersionOut(version=r["version"], created_by=r["created_by"], created_at=r["created_at"],
                              content=json.loads(r["content_json"]))
                for r in db.fetch_all(conn, "SELECT * FROM prd_versions WHERE session_id = ? ORDER BY version",
                                      (session_id,))]
    items = db.fetch_all(conn, "SELECT * FROM prd_items WHERE session_id = ? ORDER BY id", (session_id,))
    conflicts = db.fetch_all(conn, "SELECT * FROM prd_conflicts WHERE session_id = ? ORDER BY id", (session_id,))
    return PrdOut(session_id=session_id, versions=versions, items=items, conflicts=conflicts)


@router.post("/prd-conflicts/{conflict_id}/resolve", response_model=DecisionOut)
def resolve(conflict_id: int, body: ResolveIn, conn: Conn, user: CurrentUser) -> DecisionOut:
    conflict = db.fetch_one(conn, "SELECT id, session_id FROM prd_conflicts WHERE id = ?", (conflict_id,))
    if conflict is None:
        raise ApiError(404, "not_found", f"conflict {conflict_id} not found")
    visible_session(conn, user, conflict["session_id"])
    if body.choice == "merge" and not body.merged_text.strip():
        raise ApiError(422, "invalid_request", "a merge needs merged_text")
    turns.require_idle(conn, conflict["session_id"])
    try:
        result = resolve_conflict(conn, user, conflict_id, body.choice, body.merged_text)  # wrong role -> 403
    except ValueError as error:                   # already resolved
        raise ApiError(409, "conflict", str(error)) from error
    return DecisionOut(fsm_state=result.fsm_state, message=result.message, approval_id=result.approval_id)
