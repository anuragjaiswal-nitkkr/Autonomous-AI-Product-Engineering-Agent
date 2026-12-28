"""Human review: a rejected PR becomes indexed feedback and drives one more investigation; RBAC on approvals.
Plus the orchestrator integration: a classified bug runs the bug agent in the same turn."""

import json
from datetime import date

import pytest

from backend.agents import journal
from backend.agents.review import (
    ReviewError, approve_config_change, approve_pull_request, reject_config_change, reject_pull_request)
from backend.core.rbac import PermissionDenied
from backend.engine import fsm, memory
from backend.engine.orchestrator import Orchestrator
from tests.stage3.fakes import classifier_reply, clarifier_reply
from tests.stage4 import fakes
from tests.stage4.conftest import TODAY, events, start_session

COMMENT = "Also exclude REFUNDED if it ever appears; and the regression test must cover CANCELLED."


def _round_1_script() -> list[str]:
    return [
        fakes.act("read_code", "re-read the query with the reviewer's comment in mind",
                  path="sandbox_app/dashboard.py", start_line=30, end_line=45),
        fakes.conclude(
            expected_vs_actual="Only SUCCESS payments should be counted as collected.",
            evidence=[{"step": 1, "quote": "AND status != 'PENDING'"}],
            root_cause="The dashboard filter excludes only PENDING; it must count only SUCCESS.",
            confidence=0.9, recommended_action="patch",
            user_message="I revised the fix to count only successful payments."),
        *fakes.s1_patch(),
    ]


def test_rejected_pr_is_stored_indexed_and_reinvestigated_once(conn, users, knowledge, make_agent):
    session_id = start_session(conn, users["ops_user"], fakes.S1_REQUEST)
    first = make_agent(fakes.scripted(conn, fakes.scenario_1())).run(session_id)

    with pytest.raises(PermissionDenied):
        reject_pull_request(conn, knowledge, users["ops_user"], first.approval_id, COMMENT)
    with pytest.raises(ReviewError):
        reject_pull_request(conn, knowledge, users["engineer"], first.approval_id, "  ")

    review = reject_pull_request(conn, knowledge, users["engineer"], first.approval_id, COMMENT)

    assert review.fsm_state == "INVESTIGATING"
    feedback = conn.execute("SELECT * FROM feedback WHERE session_id = ?", (session_id,)).fetchone()
    assert feedback["kind"] == "rejected_pr" and feedback["human_correction"] == COMMENT
    doc = conn.execute("SELECT * FROM knowledge_docs WHERE id = ?", (review.feedback_doc,)).fetchone()
    assert doc["doc_type"] == "feedback" and COMMENT in doc["body"]
    facts = memory.get_facts(conn, session_id)
    assert facts["reviewer_feedback"].value == COMMENT and journal.review_round(conn, session_id) == 1

    llm = fakes.scripted(conn, _round_1_script())
    second = make_agent(llm).run(session_id)

    assert second.fsm_state == "AWAITING_APPROVAL" and second.approval_id != first.approval_id
    assert COMMENT in llm.calls[0][-1]["content"]                  # the comment is new evidence
    assert len(journal.load_steps(conn, session_id, 1)) == 1       # round 1 has its own steps
    assert len(journal.load_attempts(conn, session_id, 1)) == 1

    final = reject_pull_request(conn, knowledge, users["admin"], second.approval_id, "still not right")
    assert final.fsm_state == "ESCALATED"
    with pytest.raises(ReviewError):                               # already decided
        reject_pull_request(conn, knowledge, users["admin"], second.approval_id, "again")


def test_rejected_config_change_escalates_and_is_indexed(conn, users, knowledge, make_agent):
    session_id = start_session(conn, users["ops_user"], fakes.S3_REQUEST, as_of=date(2027, 2, 1))
    result = make_agent(fakes.scripted(conn, fakes.scenario_3_from_2027())).run(session_id)

    with pytest.raises(PermissionDenied):
        reject_config_change(conn, knowledge, users["engineer"], result.approval_id, "no")
    review = reject_config_change(conn, knowledge, users["admin"], result.approval_id,
                                  "Compliance has not signed off yet")
    assert review.fsm_state == "ESCALATED" and review.feedback_doc
    assert "config_change_rejected" in events(conn, session_id)


def test_orchestrator_runs_the_bug_agent_after_classification(conn, users, knowledge, make_agent):
    llm = fakes.scripted(conn, [
        clarifier_reply(sufficient=True, facts={"expected_behaviour": "match finance"}),
        classifier_reply("bug", 0.9, "The dashboard total disagrees with finance."),
        *fakes.scenario_1()])
    orchestrator = Orchestrator(conn, llm, knowledge, today=lambda: TODAY, bug_agent=make_agent(llm))
    session_id = orchestrator.create_session(users["ops_user"], "dashboard total")

    result = orchestrator.handle_message(session_id, users["ops_user"], fakes.S1_REQUEST)

    assert result.fsm_state == "AWAITING_APPROVAL", result.reply
    assert "Pull request #" in result.reply
    assert fsm.fsm_path(conn, session_id)[-3:] == ["INVESTIGATING", "PATCH_TESTING", "AWAITING_APPROVAL"]


@pytest.mark.parametrize("kind, approve, payload", [
    ("pr", approve_pull_request, {"title": "Fix the total"}),
    ("config_change", approve_config_change, {"section": "dialer", "key": "x", "new_value": True}),
])
def test_an_approval_that_fails_half_way_saves_nothing(conn, users, monkeypatch, kind, approve, payload):
    session_id = start_session(conn, users["ops_user"], fakes.S1_REQUEST)
    fsm.transition(conn, session_id, "AWAITING_APPROVAL", "test", "test setup")
    approval_id = conn.execute("INSERT INTO approvals (session_id, kind, payload_json, requested_by) VALUES (?, ?, ?, 'bug_agent')",
                               (session_id, kind, json.dumps(payload))).lastrowid

    def broken(*_args):                       # notify() is the last step: everything else was already written
        raise RuntimeError("disk full")
    monkeypatch.setattr("backend.agents.review.notify", broken)
    with pytest.raises(RuntimeError):
        approve(conn, users["admin"], approval_id)

    assert conn.execute("SELECT status, decided_by FROM approvals WHERE id = ?", (approval_id,)).fetchone()[:] == ("pending", None)
    assert conn.execute("SELECT COUNT(*) FROM tickets").fetchone()[0] == 0
    assert fsm.current_state(conn, session_id) == "AWAITING_APPROVAL"
    monkeypatch.undo()
    assert approve(conn, users["admin"], approval_id).fsm_state == "TICKET_OPEN"      # it can be retried

    with pytest.raises(PermissionDenied):     # a denial is NOT rolled back: it must stay in the audit log
        second = conn.execute("INSERT INTO approvals (session_id, kind, payload_json, requested_by) VALUES (?, ?, ?, 'bug_agent')",
                              (session_id, kind, json.dumps(payload))).lastrowid
        conn.execute("UPDATE sessions SET fsm_state = 'AWAITING_APPROVAL' WHERE id = ?", (session_id,))
        approve(conn, users["ops_user"], second)
    assert "permission_denied" in events(conn, session_id)
