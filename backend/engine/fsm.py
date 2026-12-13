"""The finite state machine that governs every session.

    THE FSM DECIDES WHAT IS ALLOWED.  THE LLM DECIDES WHAT TO DO AMONG THE ALLOWED OPTIONS.

The three tables below ARE the workflow. To change the workflow, edit a table:
  TRANSITIONS  - from each state, which states may come next
  STATE_TOOLS  - which tools an agent may use while in each state
  ROUTES       - after classification, where each label goes and which handler takes over
"""

import sqlite3
from dataclasses import dataclass

from backend.core import audit

# --------------------------------------------------------------------------- TABLE 1: transitions
TRANSITIONS: dict[str, set[str]] = {
    "NEW":               {"CLARIFYING", "ESCALATED", "CLOSED"},
    "CLARIFYING":        {"CLASSIFIED", "ESCALATED", "CLOSED"},
    "CLASSIFIED":        {"INVESTIGATING", "PM_DRAFTING", "CLARIFYING", "ESCALATED", "CLOSED"},
    "INVESTIGATING":     {"PATCH_TESTING", "AWAITING_APPROVAL", "TICKET_OPEN", "CLASSIFIED", "ESCALATED", "CLOSED"},
    "PATCH_TESTING":     {"AWAITING_APPROVAL", "INVESTIGATING", "ESCALATED"},
    "AWAITING_APPROVAL": {"TICKET_OPEN", "INVESTIGATING", "PM_DRAFTING", "ESCALATED", "CLOSED"},
    "PM_DRAFTING":       {"CONFLICT_REVIEW", "AWAITING_APPROVAL", "CLASSIFIED", "ESCALATED"},
    "CONFLICT_REVIEW":   {"PM_DRAFTING", "ESCALATED"},
    "TICKET_OPEN":       {"VALIDATING", "PM_DRAFTING", "ESCALATED"},   # PM_DRAFTING: a new PRD requirement
    "VALIDATING":        {"CLOSED", "REOPENED"},
    "REOPENED":          {"CLARIFYING", "INVESTIGATING", "PM_DRAFTING", "ESCALATED"},
    "ESCALATED":         {"CLOSED", "REOPENED"},
    "CLOSED":            {"REOPENED"},
}
STATES: frozenset[str] = frozenset(TRANSITIONS)

# --------------------------------------------------------------------------- TABLE 2: tools per state
# Note what is missing everywhere: no tool can deploy, and nothing can edit sandbox_app/ in place
# (apply_patch_isolated only edits the session's copy under runtime/workspaces/).
STATE_TOOLS: dict[str, set[str]] = {
    "NEW":               set(),
    "CLARIFYING":        {"search_knowledge", "read_session_facts"},
    "CLASSIFIED":        {"search_knowledge"},
    "INVESTIGATING":     {"search_knowledge", "read_logs", "search_code", "read_code", "read_config",
                          "query_sandbox_db", "run_sandbox_tests", "propose_config_change"},
    "PATCH_TESTING":     {"read_code", "search_code", "apply_patch_isolated", "run_sandbox_tests",
                          "generate_pr_diff", "create_pull_request"},
    "AWAITING_APPROVAL": {"generate_pr_diff"},
    "PM_DRAFTING":       {"search_knowledge", "draft_prd", "detect_conflicts"},
    "CONFLICT_REVIEW":   {"detect_conflicts", "notify_stakeholders"},
    "TICKET_OPEN":       {"create_ticket", "notify_stakeholders"},
    "VALIDATING":        {"run_sandbox_tests"},
    "REOPENED":          {"search_knowledge", "read_session_facts"},
    "ESCALATED":         {"notify_stakeholders"},
    "CLOSED":            set(),
}

# --------------------------------------------------------------------------- TABLE 3: routes
# label -> (state after CLASSIFIED, handler that takes over)
ROUTES: dict[str, tuple[str, str]] = {
    "bug":           ("INVESTIGATING", "bug_agent"),      # Stage 4
    "config_or_ops": ("INVESTIGATING", "bug_agent"),      # Stage 4 investigates, then opens an ops ticket
    "new_feature":   ("PM_DRAFTING", "pm_agent"),         # Stage 5
    "enhancement":   ("PM_DRAFTING", "pm_agent"),         # Stage 5
    "duplicate":     ("CLOSED", "link_duplicate"),        # link to the open ticket, notify requester
}


class IllegalTransition(Exception):
    pass


@dataclass(frozen=True)
class Transition:
    session_id: int
    from_state: str
    to_state: str


def current_state(conn: sqlite3.Connection, session_id: int) -> str:
    row = conn.execute("SELECT fsm_state FROM sessions WHERE id = ?", (session_id,)).fetchone()
    if row is None:
        raise LookupError(f"session {session_id} not found")
    return str(row["fsm_state"])


def can_transition(from_state: str, to_state: str) -> bool:
    return to_state in TRANSITIONS.get(from_state, set())


def transition(conn: sqlite3.Connection, session_id: int, to_state: str, actor: str, reason: str) -> Transition:
    """Move a session to `to_state` if the table allows it; persist and audit. Otherwise raise."""
    from_state = current_state(conn, session_id)
    if not can_transition(from_state, to_state):
        audit.log_event(conn, "fsm_illegal_transition", actor=actor, session_id=session_id,
                        fsm_from=from_state, fsm_to=to_state, payload={"reason": reason})
        allowed = sorted(TRANSITIONS.get(from_state, set()))
        raise IllegalTransition(f"{from_state} -> {to_state} is not allowed; allowed: {allowed}")

    conn.execute(
        "UPDATE sessions SET fsm_state = ?, updated_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') WHERE id = ?",
        (to_state, session_id),
    )
    audit.log_event(conn, "fsm_transition", actor=actor, session_id=session_id,
                    fsm_from=from_state, fsm_to=to_state, payload={"reason": reason})
    return Transition(session_id, from_state, to_state)


def is_tool_allowed(state: str, tool_name: str) -> bool:
    return tool_name in STATE_TOOLS.get(state, set())


def route_for(label: str) -> tuple[str, str]:
    """(next state, handler name) for a classification label."""
    if label not in ROUTES:
        raise ValueError(f"no route for label '{label}'")
    return ROUTES[label]


def fsm_path(conn: sqlite3.Connection, session_id: int) -> list[str]:
    """The states a session has passed through, from the audit log."""
    rows = conn.execute(
        "SELECT fsm_from, fsm_to FROM audit_logs WHERE session_id = ? AND event_type = 'fsm_transition' ORDER BY id",
        (session_id,),
    ).fetchall()
    if not rows:
        return [current_state(conn, session_id)]
    return [rows[0]["fsm_from"]] + [row["fsm_to"] for row in rows]
