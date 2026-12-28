"""Human decisions on what the agents produced. RBAC is enforced by the existing review/PRD functions.

    GET  /approvals                     approvals in sessions this user may view (filter: status, session_id)
    POST /approvals/{id}/decision       approve or reject one approval:
         pr             approve: engineer/admin -> release ticket, TICKET_OPEN
                        reject:  engineer/admin, comment required -> the agent re-investigates in a
                                 BACKGROUND turn (202 + turn_id); a 2nd rejection -> ESCALATED (200)
         config_change  approve/reject: admin only
         prd            approve: pm_stakeholder/admin; reject: not built yet -> 501
                        409 for an older PRD version or while a conflict is open (see blocked_reason)
"""

import json
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Query, Response

from backend.agents.pm_agent import approve_prd, prd_approval_problem
from backend.agents.review import (
    approve_config_change, approve_pull_request, reject_config_change, reject_pull_request)
from backend.api import turns
from backend.api.dependencies import (
    Conn, CurrentUser, Svc, can_view_session, knowledge_for, require_llm, visible_session)
from backend.api.errors import ApiError
from backend.api.schemas import ApprovalOut, ApprovalStatus, DecisionIn, DecisionOut
from backend.core import db
from backend.core.rbac import require_permission

router = APIRouter(tags=["approvals"])


@router.get("/approvals", response_model=list[ApprovalOut])
def list_approvals(conn: Conn, user: CurrentUser, status: ApprovalStatus | None = None,
                   session_id: Annotated[int | None, Query(ge=1)] = None) -> list[ApprovalOut]:
    if session_id is not None:            # 404 if it does not exist, 403 if it is not yours to see
        visible_session(conn, user, session_id)
    rows = db.fetch_all(conn, "SELECT a.*, s.user_id, s.classification FROM approvals a "
                              "JOIN sessions s ON s.id = a.session_id "
                              "WHERE (? IS NULL OR a.status = ?) AND (? IS NULL OR a.session_id = ?) ORDER BY a.id",
                        (status, status, session_id, session_id))
    return [ApprovalOut(**row, payload=json.loads(row["payload_json"]), blocked_reason=_blocked_reason(conn, row))
            for row in rows if can_view_session(user, row)]


def _blocked_reason(conn: Conn, row: dict[str, Any]) -> str | None:
    """The same rule approve_prd enforces, shown before anyone clicks."""
    if row["kind"] != "prd" or row["status"] not in ("pending", "superseded"):
        return None
    return prd_approval_problem(conn, row)


@router.post("/approvals/{approval_id}/decision", response_model=DecisionOut,
             responses={202: {"description": "PR rejected: the re-investigation runs as a background turn"}})
def decide(approval_id: int, body: DecisionIn, response: Response, background: BackgroundTasks,
           conn: Conn, user: CurrentUser, services: Svc) -> DecisionOut:
    approval = db.fetch_one(conn, "SELECT * FROM approvals WHERE id = ?", (approval_id,))
    if approval is None:
        raise ApiError(404, "not_found", f"approval {approval_id} not found")
    session_id, kind = approval["session_id"], approval["kind"]
    turns.require_idle(conn, session_id)          # never decide while a turn is changing the session

    if kind == "prd":
        if body.decision == "reject":
            raise ApiError(501, "not_implemented", "PRD rejection is not built yet (see LIMITATIONS.md). "
                                                   "Approve it, or post a new requirement to change it.")
        try:
            result = approve_prd(conn, user, approval_id)
        except ValueError as error:               # an old version, an open conflict, or already decided
            raise ApiError(409, "conflict", str(error)) from error
        return DecisionOut(fsm_state=result.fsm_state, message=result.message)

    if body.decision == "approve":
        approve = approve_pull_request if kind == "pr" else approve_config_change
        review = approve(conn, user, approval_id, body.comment)    # wrong role -> 403; already decided -> 409
        return DecisionOut(fsm_state=review.fsm_state, message=review.message, ticket_id=review.ticket_id)

    if not body.comment.strip():
        raise ApiError(422, "invalid_request", "a rejection needs a comment: it becomes evidence for the agent")
    if kind == "config_change":
        review = reject_config_change(conn, knowledge_for(conn, services), user, approval_id, body.comment)
        return DecisionOut(fsm_state=review.fsm_state, message=review.message)

    # PR rejection: check the role and the LLM BEFORE saving it, because the follow-up needs an LLM
    require_permission(conn, user, "approve_pr", session_id)
    provider = require_llm(services)
    review = reject_pull_request(conn, knowledge_for(conn, services), user, approval_id, body.comment)
    if review.fsm_state != "INVESTIGATING":       # second rejection -> ESCALATED: nothing more to run
        return DecisionOut(fsm_state=review.fsm_state, message=review.message)
    turn_id = turns.create_turn(conn, session_id, user, "review_followup", provider.mode)
    background.add_task(turns.run_review_followup, services, turn_id, session_id)
    response.status_code = 202
    return DecisionOut(fsm_state=review.fsm_state, message=review.message,
                       turn=turns.accepted(turn_id, session_id, provider.mode))
