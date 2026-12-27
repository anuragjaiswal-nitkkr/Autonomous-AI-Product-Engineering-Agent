"""GET /tickets: tickets in sessions this user may view (filter: status, session_id).

Filters are validated: an unknown status or a session_id < 1 -> 422; a session that does not exist -> 404;
a session you may not view -> 403. So a filter never silently returns [] because of a typo.
"""

from typing import Annotated

from fastapi import APIRouter, Query

from backend.api.dependencies import Conn, CurrentUser, can_view_session, visible_session
from backend.api.schemas import TicketOut, TicketStatus
from backend.core import db
from backend.core.rbac import is_allowed

router = APIRouter(tags=["tickets"])


@router.get("/tickets", response_model=list[TicketOut])
def list_tickets(conn: Conn, user: CurrentUser, status: TicketStatus | None = None,
                 session_id: Annotated[int | None, Query(ge=1)] = None) -> list[TicketOut]:
    if session_id is not None:
        visible_session(conn, user, session_id)
    rows = db.fetch_all(conn, "SELECT t.*, s.user_id, s.classification FROM tickets t "
                              "LEFT JOIN sessions s ON s.id = t.session_id "
                              "WHERE (? IS NULL OR t.status = ?) AND (? IS NULL OR t.session_id = ?) ORDER BY t.id",
                        (status, status, session_id, session_id))

    def visible(row: dict) -> bool:   # a ticket without a session: reviewers only
        return can_view_session(user, row) if row["session_id"] is not None else is_allowed(user.role, "view_any_session")

    return [TicketOut(**row) for row in rows if visible(row)]
