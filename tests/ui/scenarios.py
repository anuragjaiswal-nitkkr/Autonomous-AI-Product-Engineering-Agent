"""The demo scenarios, played ONLY through the AgentClient interface (what the screens use).

play(mode, key) runs one scenario the way a person clicks through the UI, including the human decisions
(approvals, conflict resolution) and the wrong-role attempts, and returns everything to compare across modes.
"""

import json
import re
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import pytest

from tests.stage4 import fakes as bug
from tests.stage5 import fakes as pm
from ui.client_base import ClientError

DEC_13 = date(2026, 12, 13)


@dataclass
class Played:
    session_id: int
    turns: list[dict[str, Any]] = field(default_factory=list)
    denied: list[str] = field(default_factory=list)       # "<user> <action>: <error code>"
    messages: dict[str, str] = field(default_factory=dict)  # action -> the message the screen shows
    session: dict[str, Any] = field(default_factory=dict)
    evidence: dict[str, Any] = field(default_factory=dict)
    patches: dict[str, Any] = field(default_factory=dict)
    prd: dict[str, Any] = field(default_factory=dict)
    approvals: list[dict[str, Any]] = field(default_factory=list)

    def comparable(self) -> dict[str, Any]:
        """What must be identical in both modes (ids and timestamps removed)."""
        return {
            "fsm_state": self.session["fsm_state"], "classification": self.session["classification"],
            "fsm_path": self.session["fsm_path"], "labels": self.session["labels"],
            "turns": [(t["status"], t["result"]["fsm_state"]) for t in self.turns],
            "denied": self.denied,
            "evidence": {k: v for k, v in self.evidence.items() if k != "session_id"},
            # pytest prints its own run time ("in 1.23s") inside the escalation report's test output
            "patches": re.sub(r"in \d+\.\d+s", "in <time>s", json.dumps(
                {k: v for k, v in self.patches.items() if k != "session_id"})),
            "approvals": [(a["kind"], a["status"], a["decided_by"]) for a in self.approvals],
            "prd_items": [(i["item_key"], i["status"]) for i in self.prd["items"]],
            "prd_conflicts": [(c["item_key"], c["status"], c["resolution"]) for c in self.prd["conflicts"]],
        }


def expect_denied(played: Played, username: str, action: str, call: Any) -> None:
    with pytest.raises(ClientError) as denied:
        call()
    played.denied.append(f"{username} {action}: {denied.value.code}")
    played.messages[action] = denied.value.message


def play(mode: Any, key: str) -> Played:
    ops, pm_user, engineer, admin = (mode.client(name) for name in ("ops_user", "pm_stakeholder", "engineer", "admin"))
    as_of = date(2027, 2, 1) if key == "3b" else DEC_13
    request = {"1": bug.S1_REQUEST, "2": pm.S2_REQUEST, "3a": bug.S3_REQUEST, "3b": bug.S3_REQUEST,
               "4": pm.S4_REQUEST, "5": bug.S5_REQUEST}[key]
    played = Played(ops.create_session(f"scenario {key}", as_of)["id"])
    sid = played.session_id

    def send(client: Any, text: str) -> dict[str, Any]:
        turn = client.send(sid, text)
        played.turns.append(turn)
        return turn

    def pending(kind: str) -> int:
        return next(a["id"] for a in engineer.approvals(sid) if a["kind"] == kind and a["status"] == "pending")

    if key == "2":
        for _role, text, _replies in pm.scenario_2():          # all turns are the owner's (ops_user)
            send(ops, text)
    else:
        send(ops, request)

    if key == "1":                                 # PR: ops_user may not approve, engineer may
        pr = pending("pr")
        expect_denied(played, "ops_user", "approve PR", lambda: ops.decide(pr, "approve"))
        engineer.decide(pr, "approve", "looks right")
    if key == "3b":                                # config change: admin only
        change = pending("config_change")
        expect_denied(played, "engineer", "approve config", lambda: engineer.decide(change, "approve"))
        admin.decide(change, "approve")
    if key in ("2", "4"):                          # PRD: pm_stakeholder approves; rejection is not built
        prd_approval = pending("prd")
        expect_denied(played, "ops_user", "approve PRD", lambda: ops.decide(prd_approval, "approve"))
        expect_denied(played, "pm_stakeholder", "reject PRD", lambda: pm_user.decide(prd_approval, "reject", "no"))
        pm_user.decide(prd_approval, "approve")
    if key == "4":                                 # admin contradicts agreed R2 -> conflict, not overwritten
        send(admin, pm.S4_CONFLICT)
        conflict = next(c["id"] for c in pm_user.prd(sid)["conflicts"] if c["status"] == "open")
        expect_denied(played, "ops_user", "resolve conflict", lambda: ops.resolve(conflict, "take_new"))
        pm_user.resolve(conflict, "take_new")
        pm_user.decide(pending("prd"), "approve")

    played.session = engineer.session(sid)
    played.evidence = engineer.evidence(sid)
    played.patches = engineer.patches(sid)
    played.prd = engineer.prd(sid)
    played.approvals = engineer.approvals(sid)
    return played
