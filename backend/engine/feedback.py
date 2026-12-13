"""Human feedback loop: a corrected label becomes a precedent the classifier retrieves next time.

1. store it in the feedback table (who corrected what, and why)
2. turn it into a knowledge document (doc_type "feedback") and re-index
3. the classifier's FEEDBACK context group now returns it for similar requests
"""

import sqlite3

from backend.core import audit
from backend.core.auth import User
from backend.core.rag.documents import KnowledgeDoc
from backend.core.rbac import require_permission
from backend.engine.classifier import LABELS
from backend.engine.knowledge import KnowledgeBase


def record_label_correction(
    conn: sqlite3.Connection,
    knowledge: KnowledgeBase,
    session_id: int,
    user: User,
    correct_label: str,
    comment: str,
) -> KnowledgeDoc:
    require_permission(conn, user, "correct_classification", session_id)
    if correct_label not in LABELS:
        raise ValueError(f"unknown label '{correct_label}'")

    session = conn.execute("SELECT classification FROM sessions WHERE id = ?", (session_id,)).fetchone()
    request = conn.execute(
        "SELECT content FROM messages WHERE session_id = ? AND role = 'user' ORDER BY id LIMIT 1", (session_id,)
    ).fetchone()
    ai_label = session["classification"] if session else None
    request_text = request["content"] if request else ""

    cursor = conn.execute(
        "INSERT INTO feedback (session_id, kind, ai_output, human_correction, created_by) VALUES (?, ?, ?, ?, ?)",
        (session_id, "wrong_classification", ai_label, f"{correct_label}: {comment}", user.username),
    )
    feedback_id = int(cursor.lastrowid)

    doc = KnowledgeDoc(
        id=f"FB-{feedback_id:04d}@v1",
        doc_key=f"FB-{feedback_id:04d}",
        doc_type="feedback",
        title=f"Label correction: '{ai_label}' should be '{correct_label}'",
        body=(f"Request: {request_text}\nThe AI classified this as {ai_label}. "
              f"{user.role} corrected it to {correct_label}. Reason: {comment}"),
        status="active",
        source=f"feedback #{feedback_id} by {user.username}",
    )
    knowledge.add_document(doc)
    audit.log_event(conn, "label_corrected", actor=user.username, session_id=session_id,
                    payload={"from": ai_label, "to": correct_label, "feedback_doc": doc.id})
    return doc
