"""Demo scenarios end to end through HTTP, with API_LLM_MODE=replay (recorded answers).
Tools, workspaces and pytest runs are REAL; sandbox_app/ is never modified."""

from backend.api.replay import ReplayLLM
from tests.stage4 import fakes as bug
from tests.stage4.conftest import SANDBOX_DIR, tree_hash
from tests.stage5 import fakes as pm


def run_scenario_1(api):
    session_id = api.new_session("ops_user", "Dashboard total", as_of="2026-12-13")
    turn = api.send(session_id, "ops_user", bug.S1_REQUEST)
    assert turn["status"] == "done", turn
    assert turn["llm_mode"] == "replay" and turn["result"]["llm_mode"] == "replay"   # never silent
    assert turn["result"]["classification"] == "bug"
    assert turn["result"]["fsm_state"] == "AWAITING_APPROVAL" and turn["result"]["approval_id"]
    return session_id, turn["result"]["approval_id"]


def test_scenario_1_through_http_ops_approval_denied_engineer_approval_accepted(start_api):
    sandbox_before = tree_hash(SANDBOX_DIR)
    api = start_api(ReplayLLM())
    session_id, approval_id = run_scenario_1(api)

    [pr] = api.get("/approvals", "engineer", params={"session_id": session_id}).json()
    assert pr["kind"] == "pr" and pr["status"] == "pending" and "status = 'SUCCESS'" in pr["payload"]["diff"]

    denied = api.post(f"/approvals/{approval_id}/decision", "ops_user", {"decision": "approve"})
    assert denied.status_code == 403 and denied.json()["error"]["code"] == "forbidden"

    accepted = api.post(f"/approvals/{approval_id}/decision", "engineer", {"decision": "approve",
                                                                           "comment": "looks right"})
    assert accepted.status_code == 200 and accepted.json()["fsm_state"] == "TICKET_OPEN"
    again = api.post(f"/approvals/{approval_id}/decision", "engineer", {"decision": "approve"})
    assert again.status_code == 409                                    # already decided

    tickets = api.get("/tickets", "ops_user", params={"session_id": session_id}).json()
    assert [t["id"] for t in tickets] == [accepted.json()["ticket_id"]] and "Release PR" in tickets[0]["title"]
    session = api.get(f"/sessions/{session_id}", "ops_user").json()
    assert session["fsm_path"][-3:] == ["PATCH_TESTING", "AWAITING_APPROVAL", "TICKET_OPEN"]
    assert tree_hash(SANDBOX_DIR) == sandbox_before                    # agent worked on a copy only


def test_rejecting_a_pr_starts_the_reinvestigation_as_a_background_turn(start_api):
    api = start_api(ReplayLLM())
    session_id, approval_id = run_scenario_1(api)

    no_comment = api.post(f"/approvals/{approval_id}/decision", "engineer", {"decision": "reject"})
    assert no_comment.status_code == 422
    response = api.post(f"/approvals/{approval_id}/decision", "engineer",
                        {"decision": "reject", "comment": "also exclude PENDING explicitly"})
    assert response.status_code == 202
    body = response.json()
    assert body["fsm_state"] == "INVESTIGATING" and body["turn"]["llm_mode"] == "replay"

    turn = api.wait(body["turn"]["poll"], "engineer")
    assert turn["kind"] == "review_followup"
    # the recorded script has no answers for a second round: the agent pauses, saved as a failed turn
    assert turn["status"] == "failed" and turn["error"].startswith("agent_paused")
    assert turn["result"]["fsm_state"] == "INVESTIGATING"             # state kept, can be resumed
    conn = api.db()
    assert conn.execute("SELECT COUNT(*) FROM feedback WHERE session_id = ?", (session_id,)).fetchone()[0] == 1
    conn.close()


def test_scenario_3b_only_admin_approves_the_config_change(start_api):
    api = start_api(ReplayLLM())
    session_id = api.new_session("ops_user", "Calls after 7 PM", as_of="2027-02-01")
    turn = api.send(session_id, "ops_user", bug.S3_REQUEST)
    assert turn["status"] == "done" and turn["result"]["fsm_state"] == "AWAITING_APPROVAL", turn
    approval_id = turn["result"]["approval_id"]
    [change] = api.get("/approvals", "admin", params={"status": "pending"}).json()
    assert change["kind"] == "config_change" and change["payload"]["key"] == "allow_borrower_requested_callbacks"

    for role in ("ops_user", "engineer", "pm_stakeholder"):
        response = api.post(f"/approvals/{approval_id}/decision", role, {"decision": "approve"})
        assert response.status_code == 403, role
    response = api.post(f"/approvals/{approval_id}/decision", "admin", {"decision": "approve"})
    assert response.status_code == 200 and response.json()["fsm_state"] == "TICKET_OPEN"


def test_scenario_4_prd_conflict_through_http(start_api):
    api = start_api(ReplayLLM())
    session_id = api.new_session("ops_user", "CSV export")
    turn = api.send(session_id, "ops_user", pm.S4_REQUEST)
    assert turn["status"] == "done" and turn["result"]["fsm_state"] == "AWAITING_APPROVAL", turn
    approval_id = turn["result"]["approval_id"]

    rejected = api.post(f"/approvals/{approval_id}/decision", "pm_stakeholder", {"decision": "reject",
                                                                                 "comment": "no"})
    assert rejected.status_code == 501 and rejected.json()["error"]["code"] == "not_implemented"
    assert api.post(f"/approvals/{approval_id}/decision", "ops_user", {"decision": "approve"}).status_code == 403
    approved = api.post(f"/approvals/{approval_id}/decision", "pm_stakeholder", {"decision": "approve"})
    assert approved.status_code == 200 and approved.json()["fsm_state"] == "TICKET_OPEN"

    conflict_turn = api.send(session_id, "admin", pm.S4_CONFLICT)
    assert conflict_turn["result"]["fsm_state"] == "CONFLICT_REVIEW", conflict_turn
    prd = api.get(f"/sessions/{session_id}/prd", "pm_stakeholder").json()   # PRD sessions are collaborative
    [conflict] = prd["conflicts"]
    assert conflict["item_key"] == "R2" and conflict["status"] == "open"

    url = f"/prd-conflicts/{conflict['id']}/resolve"
    assert api.post(url, "ops_user", {"choice": "take_new"}).status_code == 403
    assert api.post(url, "pm_stakeholder", {"choice": "merge"}).status_code == 422      # merge needs text
    resolved = api.post(url, "pm_stakeholder", {"choice": "take_new"})
    assert resolved.status_code == 200 and resolved.json()["fsm_state"] == "AWAITING_APPROVAL"
    assert api.post(url, "pm_stakeholder", {"choice": "take_new"}).status_code == 409   # already resolved

    prd = api.get(f"/sessions/{session_id}/prd", "ops_user").json()
    assert [v["version"] for v in prd["versions"]] == [1, 2]
    statuses = {(i["item_key"], i["status"]) for i in prd["items"]}
    assert ("R2", "superseded") in statuses and ("R2", "proposed") in statuses           # history kept
