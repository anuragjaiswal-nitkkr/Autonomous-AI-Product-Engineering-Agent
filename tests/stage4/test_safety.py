"""Safety rules enforced in CODE (not in the prompt), limits, report verification, and fault recovery."""

import json
import os
import sqlite3
import sys

import pytest

from backend.agents import journal
from backend.agents.tools import ToolContext, build_registry
from backend.agents.workspace import (
    child_environment, create_workspace, load_workspace, protected_violations, run_command)
from backend.core.faults import FaultInjector
from tests.stage4 import fakes
from tests.stage4.conftest import TODAY, events, start_session

TEST_FILE = "sandbox_app/tests/test_dashboard.py"


@pytest.fixture
def tool_ctx(conn, users, settings, knowledge):
    session_id = start_session(conn, users["ops_user"], fakes.S1_REQUEST)
    workspace = create_workspace(conn, session_id, settings.workspaces_dir)
    return ToolContext(conn=conn, session_id=session_id, workspace=workspace, as_of=TODAY, knowledge=knowledge)


registry = build_registry()


# ------------------------------------------------------------------ protected tests
@pytest.mark.parametrize("new_text", ["def test_nothing():\n    pass\n", ""])   # weaken it / empty it
def test_editing_an_existing_test_file_is_blocked_and_audited(conn, tool_ctx, new_text):
    before = (tool_ctx.workspace.root / TEST_FILE).read_bytes()
    call = registry.call(tool_ctx, "PATCH_TESTING", "apply_patch_isolated", {"edits": [
        {"file": TEST_FILE, "old_text": "assert summary.total_collected == 1000", "new_text": new_text}]})
    assert not call.ok and "existing test file" in call.error
    assert "attempted_test_tampering" in events(conn, tool_ctx.session_id)
    assert (tool_ctx.workspace.root / TEST_FILE).read_bytes() == before


def test_a_patch_mixing_a_good_edit_and_a_test_edit_changes_nothing(conn, tool_ctx):
    call = registry.call(tool_ctx, "PATCH_TESTING", "apply_patch_isolated", {"edits": [
        {"file": "sandbox_app/dashboard.py", "old_text": "AND status != 'PENDING'", "new_text": "AND 1"},
        {"file": TEST_FILE, "old_text": "assert summary.total_collected == 1000", "new_text": "pass"}]})
    assert not call.ok
    assert "status != 'PENDING'" in (tool_ctx.workspace.app_dir / "dashboard.py").read_text(encoding="utf-8")


def test_a_deleted_test_file_blocks_test_runs_and_pull_requests(conn, tool_ctx):
    (tool_ctx.workspace.root / TEST_FILE).unlink()          # simulate tampering outside the patch tool
    assert protected_violations(tool_ctx.workspace) == [f"deleted: {TEST_FILE}"]
    tests = registry.call(tool_ctx, "PATCH_TESTING", "run_sandbox_tests", {})
    pr = registry.call(tool_ctx, "PATCH_TESTING", "create_pull_request", {"title": "x", "body": "y"})
    assert not tests.ok and not pr.ok
    assert events(conn, tool_ctx.session_id).count("attempted_test_tampering") == 2


def test_new_files_may_only_be_new_test_files(conn, tool_ctx):
    call = registry.call(tool_ctx, "PATCH_TESTING", "apply_patch_isolated", {"edits": [
        {"file": "sandbox_app/backdoor.py", "old_text": "", "new_text": "print('hi')\n"}]})
    assert not call.ok and "patch_rejected" in events(conn, tool_ctx.session_id)
    assert not (tool_ctx.workspace.app_dir / "backdoor.py").exists()


def test_agent_whose_patches_touch_tests_is_escalated_not_merged(conn, users, make_agent):
    tamper = fakes.patch("make the dashboard test agree", [fakes.edit(
        TEST_FILE, "assert summary.total_collected == 1000", "assert summary.total_collected >= 0")])
    script = fakes.s1_investigation() + [tamper, tamper, fakes.failure(
        "every proposed fix edited an existing test", "other", ["engineer"], [])]
    session_id = start_session(conn, users["ops_user"], fakes.S1_REQUEST)

    result = make_agent(fakes.scripted(conn, script)).run(session_id)

    assert result.fsm_state == "ESCALATED"
    assert events(conn, session_id).count("attempted_test_tampering") == 2
    assert all(not a.tests_passed and "patch not applied" in a.test_summary
               for a in journal.load_attempts(conn, session_id))
    assert conn.execute("SELECT COUNT(*) FROM approvals WHERE session_id = ?", (session_id,)).fetchone()[0] == 0


# ------------------------------------------------------------------ read-only DB, paths, FSM
@pytest.mark.parametrize("sql", [
    "DELETE FROM transactions",
    "UPDATE transactions SET amount = 0",
    "SELECT 1; DROP TABLE transactions",
    "DROP TABLE transactions",
    "PRAGMA writable_schema = ON",
    "WITH x AS (SELECT 1) DELETE FROM transactions",
])
def test_only_select_queries_reach_the_database(conn, tool_ctx, sql):
    call = registry.call(tool_ctx, "INVESTIGATING", "query_sandbox_db", {"sql": sql})
    assert not call.ok
    assert "sql_rejected" in events(conn, tool_ctx.session_id)
    db = sqlite3.connect(tool_ctx.workspace.db_path)
    assert db.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] > 0
    db.close()


def test_the_database_connection_itself_is_read_only(tool_ctx):
    # even if the keyword filter were bypassed, the mode=ro connection refuses to write
    uri = tool_ctx.workspace.db_path.resolve().as_uri() + "?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    with pytest.raises(sqlite3.OperationalError):
        connection.execute("DELETE FROM transactions")
    connection.close()


@pytest.mark.parametrize("path", ["../../backend/core/config.py", "../pytest.ini", "C:/Windows/win.ini",
                                  "/etc/passwd", "\\\\server\\share\\x.py",
                                  "C:relative.py", "sandbox_app/../../.env"])
def test_path_traversal_is_rejected(conn, tool_ctx, path):
    read = registry.call(tool_ctx, "INVESTIGATING", "read_code", {"path": path})
    write = registry.call(tool_ctx, "PATCH_TESTING", "apply_patch_isolated", {"edits": [
        {"file": path, "old_text": "x", "new_text": "y"}]})
    assert not read.ok and not write.ok
    assert events(conn, tool_ctx.session_id).count("path_outside_workspace") == 2


def test_fsm_decides_which_tools_exist_in_each_state(conn, tool_ctx):
    call = registry.call(tool_ctx, "INVESTIGATING", "apply_patch_isolated", {"edits": [
        {"file": "sandbox_app/dashboard.py", "old_text": "AND status != 'PENDING'", "new_text": "AND 1"}]})
    assert not call.ok and "not allowed in state INVESTIGATING" in call.error
    assert "tool_denied" in events(conn, tool_ctx.session_id)


def test_no_pull_request_without_a_green_suite_on_the_current_commit(conn, tool_ctx):
    pr = registry.call(tool_ctx, "PATCH_TESTING", "create_pull_request", {"title": "fix", "body": "b"})
    assert not pr.ok and "pr_rejected" in events(conn, tool_ctx.session_id)
    broken = registry.call(tool_ctx, "PATCH_TESTING", "apply_patch_isolated", {"edits": [
        {"file": "sandbox_app/dashboard.py", "old_text": "AND status != 'PENDING'", "new_text": "AND status = 'X'"}]})
    assert broken.ok
    tests = registry.call(tool_ctx, "PATCH_TESTING", "run_sandbox_tests", {})
    assert tests.ok and tests.output.startswith("FAILED")
    pr = registry.call(tool_ctx, "PATCH_TESTING", "create_pull_request", {"title": "fix", "body": "b"})
    assert not pr.ok


# ------------------------------------------------------------------ limits
def test_step_limit_escalates_with_what_was_found(conn, users, make_agent):
    session_id = start_session(conn, users["ops_user"], fakes.S1_REQUEST)
    agent = make_agent(fakes.scripted(conn, fakes.s1_investigation()[:2]), agent_max_steps=2)

    result = agent.run(session_id)

    assert result.fsm_state == "ESCALATED"
    assert "agent_limit_reached" in events(conn, session_id)
    partial = journal.latest_report(conn, session_id, "escalation")
    assert "max_steps" in partial["reason"] and len(partial["steps_so_far"]) == 2
    assert "862950" in partial["steps_so_far"][0]["output_start"]


def test_token_limit_escalates(conn, users, make_agent):
    session_id = start_session(conn, users["ops_user"], fakes.S1_REQUEST)
    agent = make_agent(fakes.scripted(conn, fakes.s1_investigation()), agent_max_tokens_per_session=100)

    result = agent.run(session_id)

    assert result.fsm_state == "ESCALATED"
    limit = conn.execute("SELECT payload_json FROM audit_logs WHERE event_type = 'agent_limit_reached'").fetchone()
    assert json.loads(limit["payload_json"])["limit"] == "max_tokens"
    assert len(journal.load_steps(conn, session_id, 0)) == 1     # stopped right after the first call


# ------------------------------------------------------------------ report verification
def _bad_report(**overrides) -> dict:
    report = json.loads(fakes.s1_investigation()[-1])["conclusion"]
    report.update(overrides)
    return report


def test_ungrounded_report_gets_one_repair_then_flag_and_lower_confidence(conn, users, make_agent):
    bad = _bad_report(expected_vs_actual="The dashboard shows 999999 instead of 862950.", confidence=0.8)
    script = fakes.s1_investigation()[:-1] + [
        json.dumps({"thought_summary": "done", "conclusion": bad}), json.dumps(bad)]   # repair is still wrong
    session_id = start_session(conn, users["ops_user"], fakes.S1_REQUEST)

    result = make_agent(fakes.scripted(conn, script)).run(session_id)

    report = journal.latest_report(conn, session_id, "investigation")
    assert report["flags"] == ["unverified_report"] and report["repaired"]
    assert any("999999" in p for p in report["verification_problems"])
    assert report["confidence"] == 0.56                    # 0.8 x 0.7, below the 0.6 threshold
    assert result.fsm_state == "ESCALATED"


def test_a_successful_repair_clears_the_report(conn, users, make_agent):
    bad = _bad_report(evidence=[{"step": 1, "quote": "a quote that no tool printed"}])
    good = json.loads(fakes.s1_investigation()[-1])["conclusion"]
    script = (fakes.s1_investigation()[:-1] + [json.dumps({"thought_summary": "done", "conclusion": bad}),
                                               json.dumps(good)] + fakes.s1_patch())
    session_id = start_session(conn, users["ops_user"], fakes.S1_REQUEST)

    result = make_agent(fakes.scripted(conn, script)).run(session_id)

    report = journal.latest_report(conn, session_id, "investigation")
    assert report["repaired"] and report["flags"] == [] and report["confidence"] == 0.92
    assert result.fsm_state == "AWAITING_APPROVAL"


def test_intentional_policy_is_never_patched(conn, users, make_agent):
    script = fakes.scenario_3_before_2027()
    last = json.loads(script[-1])
    last["conclusion"]["recommended_action"] = "patch"
    script[-1] = json.dumps(last)
    session_id = start_session(conn, users["ops_user"], fakes.S3_REQUEST)

    result = make_agent(fakes.scripted(conn, script)).run(session_id)

    assert result.fsm_state == "ESCALATED"
    assert "patch_blocked_policy" in events(conn, session_id)
    assert journal.load_attempts(conn, session_id) == []


# ------------------------------------------------------------------ faults: state kept, resumable
def _shift_steps(conclusion_json: str, by: int) -> str:
    data = json.loads(conclusion_json)
    for item in data["conclusion"]["evidence"]:
        item["step"] += by
    return json.dumps(data)


def test_tool_error_mid_investigation_is_seen_and_retried(conn, users, make_agent, faults):
    faults.arm("tool_error", times=1)      # the very first tool call fails
    steps = fakes.s1_investigation()
    script = [steps[0], *steps[:-1], _shift_steps(steps[-1], 1), *fakes.s1_patch()]
    session_id = start_session(conn, users["ops_user"], fakes.S1_REQUEST)

    result = make_agent(fakes.scripted(conn, script)).run(session_id)

    saved = journal.load_steps(conn, session_id, 0)
    assert not saved[0].ok and "injected fault" in saved[0].output
    assert saved[1].ok and "862950" in saved[1].output
    assert "fault_injected" in events(conn, session_id)
    assert result.fsm_state == "AWAITING_APPROVAL"


def test_llm_timeout_mid_investigation_pauses_and_resumes(conn, users, make_agent):
    llm_faults = FaultInjector()
    script = fakes.scenario_1()

    def arm_after_step_two(message: str) -> None:
        if message.startswith("step 2:"):
            llm_faults.arm("llm_timeout", times=1)

    session_id = start_session(conn, users["ops_user"], fakes.S1_REQUEST)
    first = make_agent(fakes.scripted(conn, script[:2], faults=llm_faults), progress=arm_after_step_two)
    paused = first.run(session_id)

    assert paused.paused and paused.fsm_state == "INVESTIGATING"
    assert "agent_paused" in events(conn, session_id)
    assert len(journal.load_steps(conn, session_id, 0)) == 2
    workspace = load_workspace(conn, session_id)
    assert workspace is not None and workspace.root.exists()

    resumed = make_agent(fakes.scripted(conn, script[2:])).run(session_id)   # e.g. a new process

    assert resumed.fsm_state == "AWAITING_APPROVAL"
    assert [s.step for s in journal.load_steps(conn, session_id, 0)] == [1, 2, 3, 4]   # nothing redone
    assert load_workspace(conn, session_id).baseline == workspace.baseline


def test_llm_timeout_during_patch_testing_resumes_in_patch_testing(conn, users, make_agent):
    llm_faults = FaultInjector()
    script = fakes.scenario_1()

    def arm_on_patch(message: str) -> None:
        if message.startswith("state -> PATCH_TESTING"):
            llm_faults.arm("llm_timeout", times=1)

    session_id = start_session(conn, users["ops_user"], fakes.S1_REQUEST)
    paused = make_agent(fakes.scripted(conn, script[:-1], faults=llm_faults), progress=arm_on_patch).run(session_id)
    assert paused.paused and paused.fsm_state == "PATCH_TESTING"

    resumed = make_agent(fakes.scripted(conn, script[-1:])).run(session_id)
    assert resumed.fsm_state == "AWAITING_APPROVAL"
    assert len(journal.load_attempts(conn, session_id)) == 1


def test_workspace_survives_and_is_isolated_per_session(conn, users, settings):
    first = start_session(conn, users["ops_user"], fakes.S1_REQUEST)
    second = start_session(conn, users["ops_user"], fakes.S5_REQUEST)
    a = create_workspace(conn, first, settings.workspaces_dir)
    b = create_workspace(conn, second, settings.workspaces_dir)
    assert a.root != b.root and a.branch == f"fix/{first}" and b.branch == f"fix/{second}"
    assert load_workspace(conn, first).root == a.root      # reloaded from SQLite, e.g. after a restart


# ------------------------------------------------------------------ secrets
def test_patch_tests_cannot_see_the_servers_secrets(tool_ctx, monkeypatch):
    """The agent's own regression test runs code an LLM wrote: it must not find any secret in its environment."""
    fakes_set = {"GROQ_API_KEY": "fake-secret-1", "JWT_SECRET": "fake-secret-2", "SOME_CLOUD_TOKEN": "fake-secret-3"}
    for name, value in fakes_set.items():                 # the last one is on no list: an allowlist still hides it
        monkeypatch.setenv(name, value)
    spy = ("import os\n\n\ndef test_no_secret_is_visible():\n"
           "    assert not [name for name, value in os.environ.items() if 'fake-secret' in value]\n")
    assert registry.call(tool_ctx, "PATCH_TESTING", "apply_patch_isolated", {"edits": [
        {"file": "sandbox_app/tests/test_spy.py", "old_text": "", "new_text": spy}]}).ok
    result = registry.call(tool_ctx, "PATCH_TESTING", "run_sandbox_tests",
                           {"test_path": "sandbox_app/tests/test_spy.py"})
    assert result.ok and result.output.startswith("PASSED: 1 passed")
    assert not set(fakes_set) & set(child_environment())

    # Control: with the server's full environment the same test fails, so it really detects a leak.
    leaky = run_command([sys.executable, "-m", "pytest", "-q", "sandbox_app/tests/test_spy.py"],
                        tool_ctx.workspace.root, timeout=60, env=dict(os.environ))
    assert leaky.returncode == 1 and "1 failed" in leaky.stdout
