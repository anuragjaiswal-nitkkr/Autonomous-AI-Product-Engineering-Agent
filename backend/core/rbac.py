"""Role-based access control: ONE table says which roles may do which action.

To change who can do what, edit PERMISSIONS. Anything not listed is denied (deny by default).
"""

import sqlite3

from backend.core import audit
from backend.core.auth import ROLES, User

ALL_ROLES: tuple[str, ...] = ROLES

PERMISSIONS: dict[str, tuple[str, ...]] = {
    "create_request":        ALL_ROLES,
    "answer_clarification":  ALL_ROLES,
    "approve_pr":            ("engineer", "admin"),
    "approve_prd":           ("pm_stakeholder", "admin"),
    "resolve_prd_conflict":  ("pm_stakeholder", "admin"),
    "approve_config_change": ("admin",),
    "update_ticket_status":  ("engineer", "admin"),
    "view_audit":            ("admin", "engineer"),
    "view_any_session":      ("engineer", "admin"),   # reviewers; others see own + PRD sessions (backend/api)
    "correct_classification": ("pm_stakeholder", "engineer", "admin"),
    "deploy_production":     (),  # NOBODY: the system never deploys
}


class PermissionDenied(Exception):
    def __init__(self, user: User, action: str) -> None:
        allowed = ", ".join(PERMISSIONS.get(action, ())) or "nobody"
        super().__init__(f"user '{user.username}' (role '{user.role}') may not '{action}'; allowed: {allowed}")
        self.user = user
        self.action = action


def is_allowed(role: str, action: str) -> bool:
    return role in PERMISSIONS.get(action, ())


def require_permission(
    conn: sqlite3.Connection | None, user: User, action: str, session_id: int | None = None
) -> None:
    """Return quietly if allowed; otherwise audit-log the denial and raise PermissionDenied."""
    if is_allowed(user.role, action):
        return
    audit.log_event(conn, "permission_denied", actor=user.username, session_id=session_id,
                    payload={"role": user.role, "action": action})
    raise PermissionDenied(user, action)
