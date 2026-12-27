"""Who may see what: private sessions, lists filtered by visibility, audit log for reviewers only."""

import pytest

from backend.core import auth
from tests.api.conftest import PASSWORDS


@pytest.fixture
def two_ops(api):
    """A second ops user, so 'another user's session' can be tested within the same role."""
    conn = api.db()
    auth.create_user(conn, "ops_user_2", "ops_user", "ops2-pass", api.services.settings.password_hash_iterations)
    conn.close()
    PASSWORDS["ops_user_2"] = "ops2-pass"
    yield api
    PASSWORDS.pop("ops_user_2")


def test_a_user_cannot_read_or_post_to_another_users_private_session(two_ops):
    api = two_ops
    session_id = api.new_session("ops_user", "my private bug report")

    for path in (f"/sessions/{session_id}", f"/sessions/{session_id}/prd", f"/sessions/{session_id}/turns/1"):
        response = api.get(path, "ops_user_2")
        assert response.status_code == 403, path
        assert response.json()["error"]["code"] == "forbidden"
    assert api.post(f"/sessions/{session_id}/messages", "ops_user_2", {"text": "hello"}).status_code == 403
    assert api.get(f"/sessions/{session_id}", "pm_stakeholder").status_code == 403   # not a PRD session
    assert [s["id"] for s in api.get("/sessions", "ops_user_2").json()] == []

    # reviewers may read it (they approve PRs and read the audit log); the owner of course too
    for role in ("ops_user", "engineer", "admin"):
        assert api.get(f"/sessions/{session_id}", role).status_code == 200, role
    conn = api.db()
    denied = conn.execute("SELECT COUNT(*) FROM audit_logs WHERE event_type = 'permission_denied' "
                          "AND session_id = ?", (session_id,)).fetchone()[0]
    conn.close()
    assert denied >= 5                                                    # every refusal is audited


def test_prd_sessions_are_visible_to_every_role(two_ops):
    api = two_ops
    session_id = api.new_session("ops_user", "CSV export")
    conn = api.db()
    conn.execute("UPDATE sessions SET classification = 'enhancement', fsm_state = 'PM_DRAFTING' WHERE id = ?",
                 (session_id,))
    conn.close()
    for role in ("ops_user_2", "pm_stakeholder"):
        assert api.get(f"/sessions/{session_id}", role).status_code == 200, role


def test_audit_log_is_for_reviewers_with_session_filter_and_limit(api):
    first, second = api.new_session("ops_user", "one"), api.new_session("ops_user", "two")
    assert api.get("/audit", "ops_user").status_code == 403
    assert api.get("/audit", "pm_stakeholder").status_code == 403

    rows = api.get("/audit", "engineer", params={"session_id": first}).json()
    assert rows and all(r["session_id"] == first for r in rows)
    assert {r["event_type"] for r in rows} == {"session_created"}
    everything = api.get("/audit", "admin", params={"limit": 500}).json()
    newest = api.get("/audit", "admin", params={"limit": 2}).json()
    assert newest == everything[:2] and newest[0]["id"] > newest[1]["id"]        # newest first
    assert any(r["session_id"] == second for r in everything)

    for bad in (0, 501, "many"):
        response = api.get("/audit", "admin", params={"limit": bad})
        assert response.status_code == 422 and response.json()["error"]["code"] == "invalid_request"


def test_invalid_request_body_is_422(api):
    response = api.post("/sessions", "ops_user", {"title": ""})
    assert response.status_code == 422 and "title" in response.json()["error"]["message"]
    response = api.post("/approvals/1/decision", "engineer", {"decision": "maybe"})
    assert response.status_code == 422
