"""Human decisions on what the bug agent produced: pull requests and config-change proposals.

  approve PR       (engineer, admin)  -> ticket "release via the normal deployment process" -> TICKET_OPEN
  reject PR        (engineer, admin)  -> feedback stored + indexed as knowledge -> INVESTIGATING (one more
                                         round, with the comment as new evidence); a 2nd rejection -> ESCALATED
  approve config   (admin only)       -> ops ticket to apply it through the normal change process -> TICKET_OPEN
  reject config    (admin only)       -> feedback stored + indexed -> ESCALATED
Nothing here deploys code or edits config.json: approval only opens a ticket for humans.
Each approval is one database transaction: if anything fails, no status, ticket or state change is saved.
"""

import json
import sqlite3
from dataclasses import dataclass
from typing import Any

from backend.agents import journal
from backend.agents.bug_agent import notify, open_ticket, requester_role
from backend.core import audit, db
from backend.core.auth import User
from backend.core.rag.documents import KnowledgeDoc
from backend.core.rbac import require_permission
from backend.engine import fsm, memory

PERMISSION = {"pr": "approve_pr", "config_change": "approve_config_change"}


class ReviewError(Exception):
    pass


@dataclass
class ReviewResult:
    fsm_state: str
    message: str
    ticket_id: int | None = None
    feedback_doc: str | None = None


def _load_pending(conn: sqlite3.Connection, approval_id: int, kind: str) -> dict[str, Any]:
    row = conn.execute("SELECT * FROM approvals WHERE id = ?", (approval_id,)).fetchone()
    if row is None or row["kind"] != kind:
        raise ReviewError(f"approval #{approval_id} is not a {kind} approval")
    if row["status"] != "pending":
        raise ReviewError(f"approval #{approval_id} was already {row['status']}")
    if fsm.current_state(conn, row["session_id"]) != "AWAITING_APPROVAL":
        raise ReviewError(f"session {row['session_id']} is not awaiting approval")
    return {**dict(row), "payload": json.loads(row["payload_json"])}


def _load_for(conn: sqlite3.Connection, user: User, approval_id: int, kind: str) -> dict[str, Any]:
    """The pending approval, if this user may decide it. Called outside a transaction, so that a denial stays in
    the audit log."""
    approval = _load_pending(conn, approval_id, kind)
    require_permission(conn, user, PERMISSION[kind], approval["session_id"])
    return approval


def _decide(conn: sqlite3.Connection, user: User, approval: dict[str, Any], status: str, comment: str) -> None:
    conn.execute("UPDATE approvals SET status = ?, decided_by = ?, comment = ?, "
                 "decided_at = strftime('%Y-%m-%dT%H:%M:%SZ', 'now') WHERE id = ?",
                 (status, user.username, comment, approval["id"]))
    audit.log_event(conn, f"{approval['kind']}_{status}", actor=user.username, session_id=approval["session_id"],
                    payload={"approval_id": approval["id"], "comment": comment[:300]})


def record_rejection_feedback(conn: sqlite3.Connection, knowledge: Any, session_id: int, user: User,
                              kind: str, ai_output: str, comment: str) -> str:
    """Store a reviewer's rejection and index it, so future investigations retrieve it as a precedent."""
    cursor = conn.execute(
        "INSERT INTO feedback (session_id, kind, ai_output, human_correction, created_by) VALUES (?, ?, ?, ?, ?)",
        (session_id, kind, ai_output[:4000], comment, user.username))
    feedback_id = int(cursor.lastrowid)
    request = conn.execute("SELECT content FROM messages WHERE session_id = ? AND role = 'user' ORDER BY id LIMIT 1",
                           (session_id,)).fetchone()
    doc = KnowledgeDoc(
        id=f"FB-{feedback_id:04d}@v1", doc_key=f"FB-{feedback_id:04d}", doc_type="feedback",
        title=f"Reviewer rejected a {kind.replace('rejected_', '').replace('_', ' ')}",
        body=(f"Request: {request['content'] if request else ''}\nThe agent proposed: {ai_output[:600]}\n"
              f"{user.role} rejected it. Reason: {comment}"),
        status="active", source=f"feedback #{feedback_id} by {user.username}")
    if knowledge is not None:
        knowledge.add_document(doc)
    audit.log_event(conn, "feedback_indexed", actor=user.username, session_id=session_id,
                    payload={"feedback_id": feedback_id, "doc": doc.id, "kind": kind})
    return doc.id


# ------------------------------------------------------------------ pull requests
def approve_pull_request(conn: sqlite3.Connection, user: User, approval_id: int, comment: str = "") -> ReviewResult:
    _load_for(conn, user, approval_id, "pr")
    with db.transaction(conn):
        return _approve_pull_request(conn, user, approval_id, comment)


def _approve_pull_request(conn: sqlite3.Connection, user: User, approval_id: int, comment: str) -> ReviewResult:
    approval = _load_pending(conn, approval_id, "pr")     # again, now with the write lock: nobody else decided it
    _decide(conn, user, approval, "approved", comment)
    session_id = approval["session_id"]
    title = approval["payload"]["title"]
    ticket = open_ticket(conn, session_id, "bug", f"Release PR #{approval_id} via the normal deployment process: {title}",
                         "engineer", user.username, "PR approved; the agent never deploys")
    fsm.transition(conn, session_id, "TICKET_OPEN", user.username, f"PR #{approval_id} approved")
    notify(conn, session_id, [requester_role(conn, session_id)],
           f"The fix for your request was approved (PR #{approval_id}) and will be released through the "
           f"normal deployment process (ticket #{ticket}).")
    return ReviewResult("TICKET_OPEN", f"PR #{approval_id} approved; release ticket #{ticket} opened.", ticket)


def reject_pull_request(conn: sqlite3.Connection, knowledge: Any, user: User, approval_id: int,
                        comment: str) -> ReviewResult:
    if not comment.strip():
        raise ReviewError("a rejection needs a comment: it becomes evidence for the next attempt")
    approval = _load_for(conn, user, approval_id, "pr")
    _decide(conn, user, approval, "rejected", comment)
    session_id = approval["session_id"]
    payload = approval["payload"]
    doc_id = record_rejection_feedback(conn, knowledge, session_id, user, "rejected_pr",
                                       f"{payload['title']}\n{payload['diff'][:1500]}", comment)
    turn = memory.user_turn_count(conn, session_id)
    if journal.review_round(conn, session_id) >= 1:
        fsm.transition(conn, session_id, "ESCALATED", user.username, f"PR #{approval_id} rejected again")
        notify(conn, session_id, ["engineer", "pm_stakeholder"],
               f"The agent's second fix (PR #{approval_id}) was rejected: {comment[:200]}")
        return ReviewResult("ESCALATED", "Rejected again; escalated to a human.", feedback_doc=doc_id)

    memory.upsert_fact(conn, session_id, "reviewer_feedback", comment, "human", turn)
    memory.upsert_fact(conn, session_id, "review_round", "1", "tool", turn)
    fsm.transition(conn, session_id, "INVESTIGATING", user.username, f"PR #{approval_id} rejected: re-investigate")
    return ReviewResult("INVESTIGATING", "Rejected; the agent will re-investigate once with your comment.",
                        feedback_doc=doc_id)


# ------------------------------------------------------------------ config changes
def approve_config_change(conn: sqlite3.Connection, user: User, approval_id: int, comment: str = "") -> ReviewResult:
    _load_for(conn, user, approval_id, "config_change")
    with db.transaction(conn):
        return _approve_config_change(conn, user, approval_id, comment)


def _approve_config_change(conn: sqlite3.Connection, user: User, approval_id: int, comment: str) -> ReviewResult:
    approval = _load_pending(conn, approval_id, "config_change")
    _decide(conn, user, approval, "approved", comment)
    session_id = approval["session_id"]
    p = approval["payload"]
    ticket = open_ticket(conn, session_id, "config_or_ops",
                         f"Apply {p['section']}.{p['key']} = {json.dumps(p['new_value'])} via the normal change process",
                         "admin", user.username, "config change approved; the agent never edits config itself")
    fsm.transition(conn, session_id, "TICKET_OPEN", user.username, f"config change #{approval_id} approved")
    notify(conn, session_id, [requester_role(conn, session_id)],
           f"The configuration change for your request was approved (ticket #{ticket}).")
    return ReviewResult("TICKET_OPEN", f"Config change #{approval_id} approved; ticket #{ticket} opened.", ticket)


def reject_config_change(conn: sqlite3.Connection, knowledge: Any, user: User, approval_id: int,
                         comment: str) -> ReviewResult:
    if not comment.strip():
        raise ReviewError("a rejection needs a comment")
    approval = _load_for(conn, user, approval_id, "config_change")
    _decide(conn, user, approval, "rejected", comment)
    session_id = approval["session_id"]
    p = approval["payload"]
    doc_id = record_rejection_feedback(conn, knowledge, session_id, user, "rejected_config_change",
                                       f"{p['section']}.{p['key']} -> {json.dumps(p['new_value'])}: "
                                       f"{p['justification']}", comment)
    fsm.transition(conn, session_id, "ESCALATED", user.username, f"config change #{approval_id} rejected")
    notify(conn, session_id, ["engineer", requester_role(conn, session_id)],
           f"The proposed config change was rejected by {user.username}: {comment[:200]}")
    return ReviewResult("ESCALATED", "Config change rejected; escalated to a human.", feedback_doc=doc_id)
