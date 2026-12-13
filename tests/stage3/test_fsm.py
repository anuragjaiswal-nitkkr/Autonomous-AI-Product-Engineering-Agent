import sqlite3

import pytest

from backend.core.auth import User
from backend.engine import fsm
from tests.stage3.conftest import events


def make_session(conn: sqlite3.Connection, user: User, state: str = "NEW") -> int:
    cursor = conn.execute("INSERT INTO sessions (user_id, title, fsm_state) VALUES (?, ?, ?)",
                          (user.id, "test", state))
    return int(cursor.lastrowid)


def test_legal_transition_persists_and_audits(conn: sqlite3.Connection, users: dict) -> None:
    session_id = make_session(conn, users["ops_user"])

    fsm.transition(conn, session_id, "CLARIFYING", "tester", "new request")

    assert fsm.current_state(conn, session_id) == "CLARIFYING"
    row = conn.execute("SELECT * FROM audit_logs WHERE event_type = 'fsm_transition'").fetchone()
    assert (row["fsm_from"], row["fsm_to"]) == ("NEW", "CLARIFYING")
    assert '"reason": "new request"' in row["payload_json"]


def test_illegal_transition_raises_and_keeps_state(conn: sqlite3.Connection, users: dict) -> None:
    session_id = make_session(conn, users["ops_user"])
    with pytest.raises(fsm.IllegalTransition, match="NEW -> PATCH_TESTING"):
        fsm.transition(conn, session_id, "PATCH_TESTING", "tester", "skip ahead")
    assert fsm.current_state(conn, session_id) == "NEW"
    assert events(conn) == ["fsm_illegal_transition"]


def test_every_illegal_transition_is_rejected_and_audited(conn: sqlite3.Connection, users: dict) -> None:
    session_id = make_session(conn, users["ops_user"])
    attempted = 0
    for from_state in sorted(fsm.STATES):
        for to_state in sorted(fsm.STATES - fsm.TRANSITIONS[from_state]):
            conn.execute("UPDATE sessions SET fsm_state = ? WHERE id = ?", (from_state, session_id))
            with pytest.raises(fsm.IllegalTransition):
                fsm.transition(conn, session_id, to_state, "tester", "probe")
            assert fsm.current_state(conn, session_id) == from_state
            attempted += 1
    assert attempted > 100
    assert events(conn).count("fsm_illegal_transition") == attempted


def test_unknown_state_is_illegal(conn: sqlite3.Connection, users: dict) -> None:
    session_id = make_session(conn, users["ops_user"])
    with pytest.raises(fsm.IllegalTransition):
        fsm.transition(conn, session_id, "DEPLOYED", "tester", "nope")


def test_tables_are_consistent() -> None:
    assert set(fsm.STATE_TOOLS) == fsm.STATES
    for targets in fsm.TRANSITIONS.values():
        assert targets <= fsm.STATES
    for target, _handler in fsm.ROUTES.values():
        assert fsm.can_transition("CLASSIFIED", target)


@pytest.mark.parametrize(("state", "tool", "allowed"), [
    ("INVESTIGATING", "read_logs", True),
    ("INVESTIGATING", "apply_patch_isolated", False),
    ("PATCH_TESTING", "apply_patch_isolated", True),
    ("CLARIFYING", "run_sandbox_tests", False),
    ("CLOSED", "search_knowledge", False),
])
def test_tool_permissions_per_state(state: str, tool: str, allowed: bool) -> None:
    assert fsm.is_tool_allowed(state, tool) is allowed


def test_no_state_allows_deploying() -> None:
    assert not any(fsm.is_tool_allowed(state, "deploy_production") for state in fsm.STATES)


@pytest.mark.parametrize(("label", "state", "handler"), [
    ("bug", "INVESTIGATING", "bug_agent"),
    ("config_or_ops", "INVESTIGATING", "bug_agent"),
    ("new_feature", "PM_DRAFTING", "pm_agent"),
    ("enhancement", "PM_DRAFTING", "pm_agent"),
    ("duplicate", "CLOSED", "link_duplicate"),
])
def test_routing_per_label(label: str, state: str, handler: str) -> None:
    assert fsm.route_for(label) == (state, handler)


def test_fsm_path_comes_from_audit(conn: sqlite3.Connection, users: dict) -> None:
    session_id = make_session(conn, users["ops_user"])
    for state in ("CLARIFYING", "CLASSIFIED", "INVESTIGATING"):
        fsm.transition(conn, session_id, state, "tester", "step")
    assert fsm.fsm_path(conn, session_id) == ["NEW", "CLARIFYING", "CLASSIFIED", "INVESTIGATING"]
