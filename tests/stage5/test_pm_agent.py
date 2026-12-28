"""PM agent: Scenario 2 (vague AI ask -> challenged -> PRD -> approval -> tickets) and Scenario 4
(agreed requirement contradicted by a second stakeholder -> conflict, never overwritten). FakeLLM only."""

import json
from datetime import date

import pytest

from backend.agents.pm_agent import PMAgent, approve_prd, current_items, latest_prd, resolve_conflict
from backend.core.llm import FakeLLM
from backend.core.rbac import PermissionDenied
from backend.engine import fsm
from backend.engine.orchestrator import Orchestrator
from tests.stage5 import fakes

TODAY = date(2026, 12, 13)


def run_turns(conn, knowledge, users, turns, session_id=None):
    replies = [reply for _role, _text, turn_replies in turns for reply in turn_replies]
    llm = FakeLLM(responses=replies, conn=conn, cache_enabled=False)
    orchestrator = Orchestrator(conn, llm, knowledge, today=lambda: TODAY, pm_agent=PMAgent(conn, llm))
    if session_id is None:
        session_id = orchestrator.create_session(users[turns[0][0]], turns[0][1][:50])
    results = [orchestrator.handle_message(session_id, users[role], text) for role, text, _ in turns]
    return session_id, results


def pending_approval(conn, session_id):
    return conn.execute("SELECT id FROM approvals WHERE session_id = ? AND status = 'pending' ORDER BY id DESC",
                        (session_id,)).fetchone()["id"]


def test_scenario_2_vague_ai_request_is_challenged_then_becomes_an_approved_prd(conn, users, knowledge):
    session_id, results = run_turns(conn, knowledge, users, fakes.scenario_2())

    assert "solution, not a problem" in results[0].reply          # challenged, not assumed
    assert results[0].fsm_state == "CLARIFYING" and len(results[0].questions) == 2
    final = results[-1]
    assert final.classification == "new_feature" and final.fsm_state == "AWAITING_APPROVAL"
    version, prd = latest_prd(conn, session_id)
    assert version == 1 and prd["kpis"][0]["baseline"] == "unknown - to measure"
    assert any("baseline" in q for q in prd["open_questions"]) and 1 <= len(prd["alternatives"]) <= 2

    approval = pending_approval(conn, session_id)
    with pytest.raises(PermissionDenied):
        approve_prd(conn, users["ops_user"], approval)
    result = approve_prd(conn, users["pm_stakeholder"], approval)

    assert result.fsm_state == "TICKET_OPEN"
    assert {i["status"] for i in current_items(conn, session_id)} == {"agreed"}
    assert conn.execute("SELECT COUNT(*) FROM tickets WHERE session_id = ? AND type = 'feature'",
                        (session_id,)).fetchone()[0] == 3


def test_scenario_4_contradiction_of_agreed_item_goes_to_conflict_review(conn, users, knowledge):
    session_id, _ = run_turns(conn, knowledge, users, fakes.scenario_4_draft())
    approve_prd(conn, users["pm_stakeholder"], pending_approval(conn, session_id))

    _, [reply] = run_turns(conn, knowledge, users, [("admin", fakes.S4_CONFLICT,
                                                    [fakes.scenario_4_conflict_reply()])], session_id)

    assert reply.fsm_state == "CONFLICT_REVIEW" and "did not overwrite" in reply.reply
    items = {i["item_key"]: i for i in current_items(conn, session_id)}
    assert items["R2"]["status"] == "disputed" and "full phone number" in items["R2"]["text"]
    conflict = conn.execute("SELECT * FROM prd_conflicts WHERE session_id = ?", (session_id,)).fetchone()
    assert conflict["existing_text"] == items["R2"]["text"] and conflict["new_text"] == fakes.S4_CONFLICT
    assert latest_prd(conn, session_id)[0] == 1                  # nothing was rewritten

    with pytest.raises(PermissionDenied):
        resolve_conflict(conn, users["engineer"], conflict["id"], "take_new")
    resolved = resolve_conflict(conn, users["pm_stakeholder"], conflict["id"], "take_new")

    assert resolved.fsm_state == "AWAITING_APPROVAL"
    version, prd = latest_prd(conn, session_id)
    assert version == 2 and "resolved: take_new" in prd["change_log"][-1]
    history = conn.execute("SELECT text, status FROM prd_items WHERE session_id = ? AND item_key = 'R2' ORDER BY id",
                           (session_id,)).fetchall()
    assert [h["status"] for h in history] == ["superseded", "proposed"]   # the old position is kept
    assert approve_prd(conn, users["pm_stakeholder"], pending_approval(conn, session_id)).fsm_state == "TICKET_OPEN"
    assert json.loads(conn.execute("SELECT content_json FROM prd_versions WHERE session_id = ? AND version = 1",
                                   (session_id,)).fetchone()[0])["requirements"][1]["text"].endswith("phone number")


def test_merge_resolution_needs_text_and_keep_existing_keeps_the_agreed_item(conn, users, knowledge):
    session_id, _ = run_turns(conn, knowledge, users, fakes.scenario_4_draft())
    approve_prd(conn, users["pm_stakeholder"], pending_approval(conn, session_id))
    run_turns(conn, knowledge, users, [("admin", fakes.S4_CONFLICT, [fakes.scenario_4_conflict_reply()])], session_id)
    conflict_id = conn.execute("SELECT id FROM prd_conflicts WHERE session_id = ?", (session_id,)).fetchone()["id"]

    with pytest.raises(ValueError):
        resolve_conflict(conn, users["admin"], conflict_id, "merge")
    resolve_conflict(conn, users["admin"], conflict_id, "keep_existing")

    items = {i["item_key"]: i for i in current_items(conn, session_id)}
    assert items["R2"]["status"] == "agreed" and "full phone number" in items["R2"]["text"]
    assert fsm.current_state(conn, session_id) == "AWAITING_APPROVAL"


# ------------------------------------------------------------------ before PRD v1 is approved (all items 'proposed')
def saved_state(conn, session_id):
    """Everything an approval may change. Compared before/after a refused one: nothing may differ."""
    tables = ("approvals", "prd_items", "prd_versions", "prd_conflicts", "tickets", "notifications")
    rows = {t: [tuple(r) for r in conn.execute(f"SELECT * FROM {t} WHERE session_id = ? ORDER BY id", (session_id,))]
            for t in tables}
    return {**rows, "state": fsm.current_state(conn, session_id)}


def refused(conn, user, approval_id, session_id):
    before = saved_state(conn, session_id)
    with pytest.raises(ValueError) as error:
        approve_prd(conn, user, approval_id)
    assert saved_state(conn, session_id) == before
    return str(error.value)


@pytest.fixture
def early_conflict(conn, users, knowledge):
    """Scenario 4 in the 'wrong' order: the admin contradicts R2 while PRD v1 still waits for approval."""
    session_id, _ = run_turns(conn, knowledge, users, fakes.scenario_4_draft())
    v1_approval = pending_approval(conn, session_id)
    _, [reply] = run_turns(conn, knowledge, users, [("admin", fakes.S4_CONFLICT,
                                                    [fakes.scenario_4_conflict_reply()])], session_id)
    conflict_id = conn.execute("SELECT id FROM prd_conflicts WHERE session_id = ?", (session_id,)).fetchone()["id"]
    return session_id, v1_approval, conflict_id, reply


def test_a_contradiction_of_a_proposed_item_is_flagged_and_blocks_approval(conn, users, early_conflict):
    session_id, v1_approval, conflict_id, reply = early_conflict
    assert reply.fsm_state == "CONFLICT_REVIEW"
    assert "contradicts proposed (not yet approved) requirement R2" in reply.reply and "forbids" in reply.reply
    items = {i["item_key"]: i["status"] for i in current_items(conn, session_id)}
    assert items == {"R1": "proposed", "R2": "disputed", "R3": "proposed"}       # no silent R4
    assert latest_prd(conn, session_id)[0] == 1

    message = refused(conn, users["pm_stakeholder"], v1_approval, session_id)
    assert f"conflict #{conflict_id} on R2 is still open" in message


@pytest.mark.parametrize("choice, merged, expected_text", [
    ("keep_existing", "", "Exports include the borrower's full phone number"),
    ("take_new", "", fakes.S4_CONFLICT),
    ("merge", "Export the last 4 digits; full numbers only on screen", "Export the last 4 digits; full numbers only on screen"),
])
def test_every_resolution_on_a_proposed_item_still_needs_prd_approval(conn, users, early_conflict, choice, merged,
                                                                     expected_text):
    session_id, v1_approval, conflict_id, _ = early_conflict
    assert resolve_conflict(conn, users["pm_stakeholder"], conflict_id, choice, merged).fsm_state == "AWAITING_APPROVAL"

    items = {i["item_key"]: i for i in current_items(conn, session_id)}
    assert items["R2"]["text"] == expected_text
    assert {i["status"] for i in items.values()} == {"proposed"}                 # nobody approved anything yet
    assert conn.execute("SELECT COUNT(*) FROM tickets WHERE session_id = ?", (session_id,)).fetchone()[0] == 0

    statuses = dict(conn.execute("SELECT id, status FROM approvals WHERE session_id = ?", (session_id,)).fetchall())
    v2_approval = pending_approval(conn, session_id)
    assert statuses == {v1_approval: "superseded", v2_approval: "pending"}
    assert "PRD v1, which was replaced by PRD v2" in refused(conn, users["admin"], v1_approval, session_id)

    assert approve_prd(conn, users["pm_stakeholder"], v2_approval).fsm_state == "TICKET_OPEN"
    assert {i["status"] for i in current_items(conn, session_id)} == {"agreed"}
    assert "already approved" in refused(conn, users["pm_stakeholder"], v2_approval, session_id)


def test_a_new_version_without_a_conflict_supersedes_the_older_pending_approval(conn, users, knowledge):
    session_id, _ = run_turns(conn, knowledge, users, fakes.scenario_4_draft())
    v1_approval = pending_approval(conn, session_id)
    extra = json.dumps({"new_requirement": {"key": "R4", "text": "x"}, "conflicts_with": None, "explanation": "new topic"})
    run_turns(conn, knowledge, users, [("admin", "Exports must be available in Hindi too.", [extra])], session_id)

    old = conn.execute("SELECT status, comment, decided_by FROM approvals WHERE id = ?", (v1_approval,)).fetchone()
    assert tuple(old) == ("superseded", "replaced by PRD v2", None)              # no person decided it
    # A database from before this rule can still hold an old approval as 'pending': the version check refuses it too.
    conn.execute("UPDATE approvals SET status = 'pending' WHERE id = ?", (v1_approval,))
    assert "replaced by PRD v2" in refused(conn, users["pm_stakeholder"], v1_approval, session_id)


def test_a_reported_contradiction_with_an_unknown_item_is_shown_not_dropped(conn, users, knowledge):
    session_id, _ = run_turns(conn, knowledge, users, fakes.scenario_4_draft())
    odd = json.dumps({"new_requirement": {"key": "R4", "text": "x"}, "conflicts_with": "R9", "explanation": "They clash."})
    _, [reply] = run_turns(conn, knowledge, users, [("admin", fakes.S4_CONFLICT, [odd])], session_id)
    assert reply.fsm_state == "AWAITING_APPROVAL" and "'R9'" in reply.reply and "They clash." in reply.reply


def test_an_approval_that_fails_half_way_saves_nothing(conn, users, knowledge, monkeypatch):
    session_id, _ = run_turns(conn, knowledge, users, fakes.scenario_4_draft())
    approval, before = pending_approval(conn, session_id), saved_state(conn, session_id)

    def broken(*_args):                       # notify() is the LAST step: status, items, tickets, state were all written
        raise RuntimeError("disk full")
    monkeypatch.setattr("backend.agents.pm_agent.notify", broken)
    with pytest.raises(RuntimeError):
        approve_prd(conn, users["pm_stakeholder"], approval)
    assert saved_state(conn, session_id) == before

    monkeypatch.undo()
    assert approve_prd(conn, users["pm_stakeholder"], approval).fsm_state == "TICKET_OPEN"   # and it can be retried
