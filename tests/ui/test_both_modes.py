"""The two UI modes behave the same: same scenario results, same evidence, same view rules and RBAC.

Each test plays through the AgentClient interface only (what the Streamlit screens use), with the recorded
replay answers. Tools, workspaces and pytest runs are real; sandbox_app/ is never modified.
"""

import pytest

from tests.stage4 import fakes as bug
from tests.stage4.conftest import SANDBOX_DIR, tree_hash
from tests.ui.scenarios import DEC_13, play
from ui.client_base import REPLAY_ONLY, ClientError, turn_problem

EXPECTED = {   # final FSM state and label after the human decisions in scenarios.play
    "1": ("TICKET_OPEN", "bug"),
    "2": ("TICKET_OPEN", "new_feature"),
    "3a": ("CLOSED", "config_or_ops"),
    "3b": ("TICKET_OPEN", "config_or_ops"),
    "4": ("TICKET_OPEN", "enhancement"),
    "5": ("ESCALATED", "bug"),
}


@pytest.mark.parametrize("key", list(EXPECTED))
def test_each_scenario_ends_the_same_in_direct_and_api_mode(key, direct_mode, api_mode):
    sandbox_before = tree_hash(SANDBOX_DIR)
    direct, api = play(direct_mode, key), play(api_mode, key)

    assert (direct.session["fsm_state"], direct.session["classification"]) == EXPECTED[key]
    # state, label, FSM path, label history, every turn, every denial, evidence, patches, approvals, PRD
    assert direct.comparable() == api.comparable()
    assert direct.messages == api.messages                 # the same words on screen for every refusal
    assert tree_hash(SANDBOX_DIR) == sandbox_before         # both modes worked on copies only

    if key == "1":
        assert [s["tool"] for s in direct.evidence["steps"]] == [
            "query_sandbox_db", "query_sandbox_db", "search_code", "read_code"]
        assert direct.evidence["report"]["evidence"] and direct.evidence["rag_docs"]
        assert direct.denied == ["ops_user approve PR: forbidden"]
        assert direct.comparable()["approvals"] == [("pr", "approved", "engineer")]
    if key == "3a":
        assert [(h["label"], h["previous_label"]) for h in direct.session["labels"]] == [
            ("bug", None), ("config_or_ops", "bug")]
    if key == "5":
        assert [a["tests_passed"] for a in direct.patches["attempts"]] == [False, False]
        assert direct.patches["escalation"]["conflict_type"]
    if key in ("2", "4"):     # PRD rejection is not built: the client shows the API's 501 message
        assert "pm_stakeholder reject PRD: not_implemented" in direct.denied
        assert direct.messages["reject PRD"].startswith("Not built yet: PRD rejection is not built yet")


def test_view_rules_are_the_same_in_both_modes(mode):
    """ops_user must not see another user's private bug session, nor the audit log (RBAC view_audit)."""
    engineer, ops, pm_user, admin = (mode.client(n) for n in ("engineer", "ops_user", "pm_stakeholder", "admin"))
    private = engineer.create_session("engineer's bug", DEC_13)["id"]
    assert engineer.send(private, bug.S1_REQUEST)["result"]["classification"] == "bug"
    own = ops.create_session("ops_user's own", DEC_13)["id"]

    assert [s["id"] for s in ops.list_sessions()] == [own]            # the private one is not listed
    for read in (ops.session, ops.evidence, ops.patches, ops.prd, ops.approvals):
        with pytest.raises(ClientError) as denied:
            read(private)
        assert denied.value.code == "forbidden", read.__name__
    with pytest.raises(ClientError) as denied:
        pm_user.session(private)
    assert denied.value.code == "forbidden"
    for session_id in (private, own):                                 # not even for its own session
        with pytest.raises(ClientError) as denied:
            ops.audit(session_id)
        assert denied.value.code == "forbidden" and "view_audit" in denied.value.message

    assert admin.session(private)["classification"] == "bug"           # reviewers may view any session
    assert {r["event_type"] for r in engineer.audit(private)} >= {"llm_call", "tool_call"}


def test_a_message_without_a_recording_explains_replay_supports_only_the_scenarios(mode):
    ops = mode.client("ops_user")
    session_id = ops.create_session("free text", DEC_13)["id"]
    turn = ops.send(session_id, "Please make the dashboard background purple.")

    assert turn["status"] == "failed" and turn["llm_mode"] == "replay"
    assert turn_problem(turn) == REPLAY_ONLY                # a clear explanation, not a generic error
    session = ops.session(session_id)
    assert session["classification"] is None and session["labels"] == []      # no label was given
