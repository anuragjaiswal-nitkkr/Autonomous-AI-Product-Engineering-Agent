"""Scenario 4 in the "wrong" order (the admin's message before PRD v1 is approved): the API and direct mode refuse
the same things with the same words, and the real screen guides the user to the right order."""

import json
import os
import subprocess
import sys

import pytest

from backend.core.config import PROJECT_ROOT
from tests.stage5 import fakes as pm
from tests.ui.scenarios import DEC_13
from ui.client_base import ClientError


def refused(client, approval_id: int) -> str:
    with pytest.raises(ClientError) as error:
        client.decide(approval_id, "approve")
    assert error.value.status == 409 and error.value.code == "conflict"
    return error.value.message


def test_old_versions_and_open_conflicts_are_409_with_the_reason_in_both_modes(mode):
    ops, admin, pm_user = (mode.client(name) for name in ("ops_user", "admin", "pm_stakeholder"))
    sid = ops.create_session("scenario 4, early", DEC_13)["id"]
    ops.send(sid, pm.S4_REQUEST)
    [v1] = pm_user.approvals(sid)
    assert v1["status"] == "pending" and v1["blocked_reason"] is None

    assert admin.send(sid, pm.S4_CONFLICT)["result"]["fsm_state"] == "CONFLICT_REVIEW"
    [conflict] = pm_user.prd(sid)["conflicts"]
    assert (conflict["item_key"], conflict["existing_status"], conflict["status"]) == ("R2", "proposed", "open")
    [blocked] = pm_user.approvals(sid)                          # the list already says why (the UI shows it)
    assert "is still open" in blocked["blocked_reason"]
    assert blocked["blocked_reason"] in refused(pm_user, v1["id"])
    assert {i["status"] for i in pm_user.prd(sid)["items"]} == {"proposed", "disputed"}   # nothing was agreed

    pm_user.resolve(conflict["id"], "take_new")
    old, new = pm_user.approvals(sid)
    assert (old["status"], new["status"]) == ("superseded", "pending") and new["blocked_reason"] is None
    assert "PRD v1, which was replaced by PRD v2" in refused(pm_user, old["id"])
    assert pm_user.session(sid)["fsm_state"] == "AWAITING_APPROVAL"

    assert pm_user.decide(new["id"], "approve")["fsm_state"] == "TICKET_OPEN"
    assert "already approved" in refused(pm_user, new["id"])


SCRIPT = """
import json, sys
from pathlib import Path
from streamlit.testing.v1 import AppTest
import backend.agents.workspace                      # keeps using the real sandbox_app/
import backend.core.config as config
config.PROJECT_ROOT = Path(sys.argv[1])              # the app's runtime/demo/ goes to a temporary folder
sys.path.insert(0, ".")
from tests.stage5.fakes import S4_CONFLICT

def look(app):
    return {"exceptions": [str(e.value) for e in app.exception], "errors": [e.value for e in app.error],
            "admin_button": [b.label for b in app.button if b.label.startswith("Send suggested message as admin")],
            "hint": [i.value for i in app.info if i.value.startswith("**Next step:** approve PRD v1")],
            "approve_disabled": [b.disabled for b in app.button if b.label == "Approve"],
            "captions": [c.value for c in app.caption if c.value.startswith("Cannot be approved")],
            "state": [m.value for m in app.metric if m.label == "FSM state"]}

def button(app, start): return next(b for b in app.button if b.label.startswith(start))
def act_as(app, name): return next(s for s in app.selectbox if s.label.startswith("Log in as")).select(name).run()

report = {}
right = AppTest.from_file("ui/app.py", default_timeout=120).run()          # the intended order
button(right, "4 Report export").click().run(); report["drafted"] = look(right)
act_as(right, "pm_stakeholder"); button(right, "Approve").click().run(); report["approved"] = look(right)
button(right, "Send suggested message as admin").click().run(); report["conflict_agreed"] = look(right)
early = AppTest.from_file("ui/app.py", default_timeout=120).run()          # the admin types it too early
button(early, "4 Report export").click().run(); act_as(early, "admin")
early.chat_input[0].set_value(S4_CONFLICT).run(); report["conflict_proposed"] = look(early)
print(json.dumps(report))
"""


def test_the_screen_offers_the_admin_message_only_after_prd_v1_is_approved(tmp_path):
    env = {**os.environ, "PUBLIC_DEMO": "true", "PYTHONIOENCODING": "utf-8"}
    run = subprocess.run([sys.executable, "-c", SCRIPT, str(tmp_path)], cwd=PROJECT_ROOT, env=env,
                         capture_output=True, text=True, encoding="utf-8", timeout=240)
    assert run.returncode == 0, run.stderr[-2000:]
    report = json.loads(run.stdout.strip().splitlines()[-1])
    assert all(page["exceptions"] == [] and page["errors"] == [] for page in report.values())

    drafted, approved = report["drafted"], report["approved"]
    assert drafted["admin_button"] == [] and len(drafted["hint"]) == 1 and drafted["approve_disabled"] == [False]
    assert len(approved["admin_button"]) == 1 and approved["hint"] == [] and approved["state"] == ["TICKET_OPEN"]
    assert report["conflict_agreed"]["state"] == ["CONFLICT_REVIEW"]

    early = report["conflict_proposed"]                         # typed before the approval: flagged, approval blocked
    assert early["state"] == ["CONFLICT_REVIEW"] and early["hint"] == [] and early["admin_button"] == []
    assert early["approve_disabled"] == [True] and "is still open" in early["captions"][0]
