"""The three bug-agent scenarios end to end: scripted LLM, real tools, real workspace, real pytest runs."""

import json
from datetime import date

import pytest

from backend.agents import journal
from backend.agents.review import approve_config_change, approve_pull_request
from backend.agents.workspace import load_workspace
from backend.core.rbac import PermissionDenied
from backend.engine import fsm
from backend.engine.classifier import classification_history
from tests.stage4 import fakes
from tests.stage4.conftest import SANDBOX_DIR, events, start_session, tree_hash


def approvals(conn, session_id):
    rows = conn.execute("SELECT * FROM approvals WHERE session_id = ? ORDER BY id", (session_id,)).fetchall()
    return [{**dict(r), "payload": json.loads(r["payload_json"])} for r in rows]


def notified_roles(conn, session_id):
    return {r["user_role"] for r in conn.execute("SELECT user_role FROM notifications WHERE session_id = ?",
                                                  (session_id,))}


# ------------------------------------------------------------------ Scenario 1
def test_scenario_1_dashboard_bug_is_patched_tested_and_sent_for_review(conn, users, make_agent):
    sandbox_before = tree_hash(SANDBOX_DIR)
    session_id = start_session(conn, users["ops_user"], fakes.S1_REQUEST)

    result = make_agent(fakes.scripted(conn, fakes.scenario_1())).run(session_id)

    assert result.fsm_state == "AWAITING_APPROVAL", result.message
    steps = journal.load_steps(conn, session_id, 0)
    assert [s.tool for s in steps] == ["query_sandbox_db", "query_sandbox_db", "search_code", "read_code"]
    # the real numbers, from the real (workspace copy of the) database
    assert "SUCCESS | 114 | 862950" in steps[0].output
    assert "REVERSED | 14 | 118300" in steps[0].output and "CANCELLED | 9 | 83800" in steps[0].output
    assert "1065050" in steps[1].output
    assert "sandbox_app/dashboard.py:39:" in steps[2].output

    report = journal.latest_report(conn, session_id, "investigation")
    assert report["flags"] == [] and report["verification_problems"] == []
    assert report["confidence"] == 0.92

    attempt = journal.load_attempts(conn, session_id)[0]
    assert attempt.tests_passed and "42 passed" in attempt.test_summary   # 41 existing + 1 regression test
    assert "-              AND status != 'PENDING'" in attempt.diff
    assert "+              AND status = 'SUCCESS'" in attempt.diff
    assert fakes.S1_TEST_PATH in attempt.diff

    [pr] = approvals(conn, session_id)
    assert pr["kind"] == "pr" and pr["status"] == "pending"
    assert pr["payload"]["branch"] == f"fix/{session_id}"
    assert "status = 'SUCCESS'" in pr["payload"]["diff"]
    assert {"engineer", "ops_user"} <= notified_roles(conn, session_id)
    assert result.approval_id == pr["id"]

    # the real sandbox_app/ was never touched; the change lives only in the session's workspace
    assert tree_hash(SANDBOX_DIR) == sandbox_before
    workspace = load_workspace(conn, session_id)
    assert "status = 'SUCCESS'" in (workspace.app_dir / "dashboard.py").read_text(encoding="utf-8")
    assert "status != 'PENDING'" in (SANDBOX_DIR / "dashboard.py").read_text(encoding="utf-8")


def test_scenario_1_only_engineer_or_admin_can_approve_and_nothing_is_deployed(conn, users, make_agent):
    session_id = start_session(conn, users["ops_user"], fakes.S1_REQUEST)
    result = make_agent(fakes.scripted(conn, fakes.scenario_1())).run(session_id)

    with pytest.raises(PermissionDenied):
        approve_pull_request(conn, users["ops_user"], result.approval_id)
    assert "permission_denied" in events(conn, session_id)
    assert fsm.current_state(conn, session_id) == "AWAITING_APPROVAL"

    review = approve_pull_request(conn, users["engineer"], result.approval_id, "looks right")
    assert review.fsm_state == "TICKET_OPEN"
    assert approvals(conn, session_id)[0]["status"] == "approved"
    ticket = conn.execute("SELECT * FROM tickets WHERE id = ?", (review.ticket_id,)).fetchone()
    assert "normal deployment process" in ticket["title"] and ticket["type"] == "bug"
    assert "deploy" not in " ".join(events(conn, session_id)).replace("deployment", "")


# ------------------------------------------------------------------ Scenario 3
def test_scenario_3_before_2027_is_closed_as_working_as_intended(conn, users, make_agent):
    session_id = start_session(conn, users["ops_user"], fakes.S3_REQUEST, as_of=date(2026, 12, 13))

    result = make_agent(fakes.scripted(conn, fakes.scenario_3_before_2027())).run(session_id)

    assert result.fsm_state == "CLOSED", result.message
    steps = journal.load_steps(conn, session_id, 0)
    assert steps[0].output.startswith("dialer.log: 18 matching lines")
    assert "COMP-001@v1" in steps[2].output and "COMP-001@v2" not in steps[2].output   # v1 in force
    assert "[doc:COMP-001]" in result.message and "working as intended" in result.message

    history = classification_history(conn, session_id)
    assert [h["label"] for h in history] == ["bug", "config_or_ops"]
    assert history[-1]["evidence"]["previous_label"] == "bug"
    assert "COMP-001" in history[-1]["evidence"]["new_evidence"]
    assert fsm.fsm_path(conn, session_id)[-4:] == ["INVESTIGATING", "CLASSIFIED", "INVESTIGATING", "CLOSED"]
    assert approvals(conn, session_id) == []                      # nothing to approve
    assert journal.load_attempts(conn, session_id) == []          # never patched
    assert load_workspace(conn, session_id) is not None


def test_scenario_3_from_2027_proposes_admin_only_config_change(conn, users, make_agent):
    session_id = start_session(conn, users["ops_user"], fakes.S3_REQUEST, as_of=date(2027, 2, 1))

    result = make_agent(fakes.scripted(conn, fakes.scenario_3_from_2027())).run(session_id)

    assert result.fsm_state == "AWAITING_APPROVAL", result.message
    steps = journal.load_steps(conn, session_id, 0)
    assert "COMP-001@v2" in steps[2].output                       # v2 in force on 2027-02-01
    [change] = approvals(conn, session_id)
    assert change["kind"] == "config_change" and change["status"] == "pending"
    assert change["payload"]["key"] == "allow_borrower_requested_callbacks"
    assert change["payload"]["new_value"] is True and change["payload"]["current_value"] is False
    assert "admin" in notified_roles(conn, session_id)
    assert journal.load_attempts(conn, session_id) == []          # no patch
    assert classification_history(conn, session_id)[-1]["label"] == "config_or_ops"
    # proposed, never applied: the workspace config still has the old value
    config = json.loads((load_workspace(conn, session_id).app_dir / "config.json").read_text(encoding="utf-8"))
    assert config["dialer"]["allow_borrower_requested_callbacks"] is False

    for role in ("ops_user", "engineer", "pm_stakeholder"):
        with pytest.raises(PermissionDenied):
            approve_config_change(conn, users[role], change["id"])
    review = approve_config_change(conn, users["admin"], change["id"], "Compliance signed off")
    assert review.fsm_state == "TICKET_OPEN"
    assert json.loads((SANDBOX_DIR / "config.json").read_text(encoding="utf-8"))["dialer"][
        "allow_borrower_requested_callbacks"] is False


def test_scenario_3_a_calling_window_change_is_refused_in_code(conn, users, make_agent):
    script = fakes.scenario_3_from_2027()
    last = json.loads(script[-1])
    last["conclusion"]["config_change"] = {"section": "dialer", "key": "calling_window_end_hour",
                                           "new_value": 21, "justification": "agents want to call later"}
    script[-1] = json.dumps(last)
    session_id = start_session(conn, users["ops_user"], fakes.S3_REQUEST, as_of=date(2027, 2, 1))

    result = make_agent(fakes.scripted(conn, script)).run(session_id)

    assert result.fsm_state == "ESCALATED"
    assert "forbidden_config_change" in events(conn, session_id)
    assert approvals(conn, session_id) == []


# ------------------------------------------------------------------ Scenario 5
def test_scenario_5_two_failed_attempts_escalate_with_business_conflict(conn, users, make_agent):
    sandbox_before = tree_hash(SANDBOX_DIR)
    session_id = start_session(conn, users["ops_user"], fakes.S5_REQUEST)

    result = make_agent(fakes.scripted(conn, fakes.scenario_5())).run(session_id)

    assert result.fsm_state == "ESCALATED", result.message
    first, second = journal.load_attempts(conn, session_id)
    for attempt in (first, second):
        assert not attempt.tests_passed
        assert "test_minimum_settlement_floor" in attempt.test_output
    assert "campaign_code is not None" in first.diff
    assert 'Decimal("50")' in second.diff
    assert "test_minimum_settlement_floor" in second.wrong_assumption

    escalation = journal.latest_report(conn, session_id, "escalation")
    assert escalation["conflict_type"] == "business_rule_conflict"
    assert "FIN-012" in escalation["analysis"]
    assert len(escalation["attempts"]) == 2 and all(a["diff"] for a in escalation["attempts"])
    assert any("test_minimum_settlement_floor" in line for line in escalation["attempts"][0]["failing_tests"])
    # the rounding fix alone is safe: every existing test stays green
    partial = escalation["safe_partial_fix"]
    assert partial is not None and "ROUND_HALF_UP" in partial["diff"] and "41 passed" in partial["tests"]
    assert {"engineer", "pm_stakeholder"} <= notified_roles(conn, session_id)
    assert approvals(conn, session_id) == []                 # no PR for a red suite
    assert "patch_escalated" in events(conn, session_id)
    assert tree_hash(SANDBOX_DIR) == sandbox_before
