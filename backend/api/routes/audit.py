"""GET /audit: the audit trail, newest first (RBAC 'view_audit': engineer, admin)."""

import json
from typing import Annotated

from fastapi import APIRouter, Query

from backend.api.dependencies import Conn, CurrentUser
from backend.api.schemas import AuditOut
from backend.core import db
from backend.core.rbac import require_permission

router = APIRouter(tags=["audit"])


@router.get("/audit", response_model=list[AuditOut])
def list_audit(conn: Conn, user: CurrentUser, session_id: Annotated[int | None, Query(ge=1)] = None,
               limit: Annotated[int, Query(ge=1, le=500)] = 100) -> list[AuditOut]:
    require_permission(conn, user, "view_audit", session_id)        # ops_user / pm_stakeholder -> 403
    rows = db.fetch_all(conn, "SELECT * FROM audit_logs WHERE (? IS NULL OR session_id = ?) ORDER BY id DESC LIMIT ?",
                        (session_id, session_id, limit))
    return [AuditOut(**row, payload=json.loads(row["payload_json"]) if row["payload_json"] else None)
            for row in rows]
