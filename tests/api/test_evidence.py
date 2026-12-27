"""The bug agent's evidence is the same in direct mode (Streamlit, in-process) and through the API.

Scenario 1 is run twice from the same recorded LLM answers: once directly with the orchestrator (what the
Streamlit app does) on its own database, once through HTTP. GET /sessions/{id}/evidence must return exactly
what the Evidence tab shows for the direct run (journal.evidence_view).
"""

from datetime import date
from pathlib import Path

from backend.agents import journal
from backend.agents.bug_agent import BugAgent, set_session_as_of
from backend.agents.pm_agent import PMAgent
from backend.api.replay import ReplayLLM, script_for
from backend.core import auth, db
from backend.core.llm import FakeLLM
from backend.core.rag.documents import seed_knowledge
from backend.engine.knowledge import KnowledgeBase
from backend.engine.orchestrator import Orchestrator
from tests.stage2.conftest import KNOWLEDGE_DIR, make_settings
from tests.stage4 import fakes as bug

AS_OF = date(2026, 12, 13)


def run_scenario_1_direct(tmp_path: Path, embedder, rag_index_dir: Path) -> dict:
    """Exactly how ui/app.py wires things: orchestrator + bug agent in-process, no API."""
    settings = make_settings(tmp_path, workspaces_dir=tmp_path / "workspaces", rag_index_dir=rag_index_dir)
    conn = db.connect(settings.app_db_path)
    db.init_db(conn)
    users = {u.role: u for u in auth.seed_demo_users(conn, settings)}
    seed_knowledge(conn, KNOWLEDGE_DIR)
    knowledge = KnowledgeBase(conn, embedder, rag_index_dir)
    llm = FakeLLM(responses=script_for(bug.S1_REQUEST, AS_OF), model="replay", conn=conn, cache_enabled=False)
    orchestrator = Orchestrator(conn, llm, knowledge, today=lambda: AS_OF, pm_agent=PMAgent(conn, llm),
                                bug_agent=BugAgent(conn, llm, knowledge, settings, today=lambda: AS_OF))
    session_id = orchestrator.create_session(users["ops_user"], "Dashboard total")
    set_session_as_of(conn, session_id, AS_OF, "test")
    assert orchestrator.handle_message(session_id, users["ops_user"], bug.S1_REQUEST).fsm_state == "AWAITING_APPROVAL"
    evidence = journal.evidence_view(conn, session_id)
    conn.close()
    return evidence


def test_api_evidence_matches_the_direct_mode_evidence_tab(tmp_path, start_api, embedder, api_rag_index_dir):
    direct = run_scenario_1_direct(tmp_path / "direct", embedder, api_rag_index_dir)

    api = start_api(ReplayLLM())
    session_id = api.new_session("ops_user", "Dashboard total", as_of=AS_OF.isoformat())
    turn = api.send(session_id, "ops_user", bug.S1_REQUEST)
    assert turn["result"]["fsm_state"] == "AWAITING_APPROVAL"
    assert turn["result"]["evidence"] == []        # the CLASSIFIER cited no documents in this recording...

    response = api.get(f"/sessions/{session_id}/evidence", "ops_user")
    assert response.status_code == 200
    via_api = response.json()
    # ...but the bug agent's evidence is all there: 4 tool calls with real outputs and a verified report
    assert [s["tool"] for s in via_api["steps"]] == ["query_sandbox_db", "query_sandbox_db", "search_code", "read_code"]
    assert "SUCCESS | 114 | 862950" in via_api["steps"][0]["output"]
    assert via_api["report"]["evidence"] and via_api["report"]["flags"] == []
    assert via_api["rag_docs"]

    assert via_api == {"session_id": session_id, **direct}   # identical to the direct-mode Evidence tab


def test_evidence_follows_the_session_view_rule(api):
    session_id = api.new_session("ops_user", "private")
    assert api.get(f"/sessions/{session_id}/evidence", "pm_stakeholder").status_code == 403
    empty = api.get(f"/sessions/{session_id}/evidence", "engineer").json()
    assert empty == {"session_id": session_id, "steps": [], "report": None, "rag_docs": []}
    assert api.get("/sessions/999/evidence", "engineer").status_code == 404
