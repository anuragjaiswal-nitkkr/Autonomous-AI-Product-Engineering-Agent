"""List filters are validated: a wrong value is an explained 422/404/403, never a silent empty list."""

import pytest


@pytest.mark.parametrize("query", [{"status": "null"}, {"status": "closed"}, {"status": ""}, {"session_id": 0},
                                   {"session_id": -1}, {"session_id": "abc"}])
def test_invalid_ticket_filters_are_422_with_an_explanation(api, query):
    response = api.get("/tickets", "engineer", params=query)
    assert response.status_code == 422
    error = response.json()["error"]
    assert error["code"] == "invalid_request" and list(query)[0] in error["message"]


def test_the_exact_request_from_docs_is_now_422(api):
    response = api.get("/tickets?status=null&session_id=0", "engineer")
    assert response.status_code == 422
    message = response.json()["error"]["message"]
    assert "status" in message and "'open'" in message and "session_id" in message


def test_valid_ticket_filters_still_work(api):
    session_id = api.new_session("ops_user")
    conn = api.db()
    conn.execute("INSERT INTO tickets (session_id, type, title, assignee_role) VALUES (?, 'bug', 'fix it', 'engineer')",
                 (session_id,))
    conn.close()
    assert [t["title"] for t in api.get("/tickets", "engineer", params={"status": "open"}).json()] == ["fix it"]
    assert len(api.get("/tickets", "ops_user", params={"session_id": session_id}).json()) == 1
    assert api.get("/tickets", "engineer", params={"session_id": 999}).status_code == 404      # no such session
    assert api.get("/tickets", "pm_stakeholder", params={"session_id": session_id}).status_code == 403  # not yours


def test_approval_and_audit_filters_are_validated_too(api):
    assert api.get("/approvals", "engineer", params={"status": "done"}).status_code == 422
    assert api.get("/approvals", "engineer", params={"session_id": 0}).status_code == 422
    assert api.get("/approvals", "engineer", params={"session_id": 999}).status_code == 404
    assert api.get("/approvals", "engineer", params={"status": "pending"}).status_code == 200
    assert api.get("/audit", "engineer", params={"session_id": 0}).status_code == 422
