"""GET /sessions/{id}/patches (patch attempts + escalation report) follows the same session-view rule as
every other session endpoint. Its content is checked against direct mode in tests/ui/test_both_modes.py."""


def test_patches_follow_the_session_view_rule(api):
    session_id = api.new_session("ops_user", "private bug report")

    assert api.get(f"/sessions/{session_id}/patches", "pm_stakeholder").status_code == 403   # not the owner
    denied = api.get(f"/sessions/{session_id}/patches", "pm_stakeholder").json()
    assert denied["error"]["code"] == "forbidden"
    for role in ("ops_user", "engineer", "admin"):                     # the owner and the reviewers
        response = api.get(f"/sessions/{session_id}/patches", role)
        assert response.status_code == 200, role
        assert response.json() == {"session_id": session_id, "attempts": [], "escalation": None}
    assert api.get("/sessions/999/patches", "engineer").status_code == 404
    assert api.client.get(f"/sessions/{session_id}/patches").status_code == 401        # no token


def test_session_detail_has_the_label_history(api):
    session_id = api.new_session("ops_user", "not classified yet")
    assert api.get(f"/sessions/{session_id}", "ops_user").json()["labels"] == []
