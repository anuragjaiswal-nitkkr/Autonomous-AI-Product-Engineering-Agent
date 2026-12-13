"""What happens after classification: move through the FSM and hand over to the right handler.

Routing only records where the session went. The bug agent (Stage 4) is then run by the
orchestrator when one is attached; the PM agent (Stage 5) is still a clearly named stub.
"""

import sqlite3

from backend.core import audit
from backend.core.auth import User
from backend.engine import fsm, memory
from backend.engine.classifier import Classification

STUB_NOTES: dict[str, str] = {
    "bug_agent": "routed to bug agent (Stage 4)",
    "pm_agent": "routed to PM agent (Stage 5)",
}


def route(
    conn: sqlite3.Connection, session_id: int, classification: Classification, actor: str,
    requester: User, turn: int, reason: str,
) -> str:
    """CLASSIFIED -> route target, then run the handler. Returns the reply text for the user."""
    target, handler = fsm.route_for(classification.label)
    if fsm.current_state(conn, session_id) != "CLASSIFIED":
        fsm.transition(conn, session_id, "CLASSIFIED", actor, reason)
    fsm.transition(conn, session_id, target, actor, f"route {classification.label} -> {handler}")

    if handler == "link_duplicate":
        return link_duplicate(conn, session_id, classification, actor, requester, turn)
    note = STUB_NOTES[handler]
    audit.log_event(conn, "routed", actor=actor, session_id=session_id,
                    payload={"handler": handler, "note": note, "label": classification.label})
    return f"Next step: {note}."


def link_duplicate(
    conn: sqlite3.Connection, session_id: int, classification: Classification, actor: str,
    requester: User, turn: int,
) -> str:
    ticket = classification.duplicate_of or "unknown"
    memory.upsert_fact(conn, session_id, "duplicate_of", ticket, "rag", turn)
    conn.execute(
        "INSERT INTO notifications (user_role, session_id, message) VALUES (?, ?, ?)",
        (requester.role, session_id,
         f"Your request was linked to open ticket {ticket}; you will get updates there."),
    )
    audit.log_event(conn, "duplicate_linked", actor=actor, session_id=session_id,
                    payload={"duplicate_of": ticket, "notified_role": requester.role})
    return f"This matches open ticket {ticket}. I linked your request to it and closed this one; you'll be notified of updates."
