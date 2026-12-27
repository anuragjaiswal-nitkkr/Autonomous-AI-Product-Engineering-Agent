"""Replay mode: recorded LLM answers for the demo scenarios. Used ONLY when API_LLM_MODE=replay.

The answers are the same scripted ones the tests and the Streamlit offline mode use
(tests/stage3|4|5/fakes.py), so every scenario can be run through the API without a Groq key or quota.
Tools, workspaces, pytest runs and the database stay REAL; only the LLM's words are recorded.
It is never chosen silently: /health and every turn result say llm_mode = "replay", and the audit log
shows model "replay".

A session's script is picked from its FIRST message (and its as_of date, for Scenario 3). Any other
message has no recorded answer, so that turn fails with llm_unavailable. Scripts are kept in memory:
after a server restart a half-finished replay session cannot continue (start a new one).
"""

import sqlite3
import threading
from datetime import date

from backend.core.llm import FakeLLM, LLMClient
from tests.stage3.fakes import classifier_reply, clarifier_reply
from tests.stage4 import fakes as bug
from tests.stage5 import fakes as pm

SUFFICIENT = clarifier_reply(sufficient=True, facts={"expected_behaviour": "as described in the request"})
COMP_001_V2_FROM = date(2027, 1, 1)


def _bug_script(steps: list[str]) -> list[str]:
    """Clarifier says 'enough information', classifier says 'bug', then the bug agent's steps."""
    return [SUFFICIENT, classifier_reply("bug", 0.88, "Classified from the request and facts."), *steps]


def _pm_script(turns: list[tuple[str, str, list[str]]], extra: tuple[str, ...] = ()) -> list[str]:
    return [reply for _role, _text, replies in turns for reply in replies] + list(extra)


def script_for(first_message: str, as_of: date | None) -> list[str]:
    """The recorded answers for a scenario's first message; [] if the message is not a demo scenario."""
    text = first_message.strip()
    if text == bug.S1_REQUEST:
        return _bug_script(bug.scenario_1())
    if text == bug.S3_REQUEST:
        policy_v2 = as_of is not None and as_of >= COMP_001_V2_FROM
        return _bug_script(bug.scenario_3_from_2027() if policy_v2 else bug.scenario_3_before_2027())
    if text == bug.S5_REQUEST:
        return _bug_script(bug.scenario_5())
    if text == pm.S2_REQUEST:
        return _pm_script(pm.scenario_2())
    if text == pm.S4_REQUEST:
        return _pm_script(pm.scenario_4_draft(), (pm.scenario_4_conflict_reply(),))
    return []


class ReplayLLM:
    mode = "replay"

    def __init__(self) -> None:
        self._clients: dict[int, FakeLLM] = {}     # one script per session, consumed turn by turn
        self._lock = threading.Lock()              # turns of different sessions run in parallel threads

    def client_for(self, conn: sqlite3.Connection, session_id: int, text: str) -> LLMClient:
        with self._lock:
            client = self._clients.get(session_id)
            if client is None:
                first = conn.execute("SELECT content FROM messages WHERE session_id = ? AND role = 'user' "
                                     "ORDER BY id LIMIT 1", (session_id,)).fetchone()
                row = conn.execute("SELECT as_of FROM sessions WHERE id = ?", (session_id,)).fetchone()
                as_of = date.fromisoformat(row["as_of"]) if row and row["as_of"] else None
                script = script_for(first["content"] if first else text, as_of)
                client = FakeLLM(responses=script, model="replay", conn=conn, cache_enabled=False)
                self._clients[session_id] = client
            client.conn = conn    # this turn's connection (the previous turn's one is closed)
            return client
