"""Minimal Streamlit demo UI. Calls the orchestrator and agents in-process (no API layer).

    streamlit run ui/app.py

Sidebar: role, "today" (as_of), model / offline mode, scenario quick-load. Main: chat + tabs for the FSM,
evidence, PR diff / PRD, approvals (RBAC enforced) and the audit log. Uses its own database,
runtime/demo/demo.db; sandbox_app/ is never modified (the bug agent works on runtime/demo/workspaces/).
"""

import json
import sys
from datetime import date
from pathlib import Path
from typing import Any

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.agents import journal  # noqa: E402
from backend.agents.bug_agent import BugAgent, set_session_as_of  # noqa: E402
from backend.agents.pm_agent import PMAgent, approve_prd, latest_prd, resolve_conflict  # noqa: E402
from backend.agents.review import (  # noqa: E402
    approve_config_change, approve_pull_request, reject_config_change, reject_pull_request)
from backend.core import auth, db  # noqa: E402
from backend.core.config import PROJECT_ROOT, get_settings  # noqa: E402
from backend.core.llm import FakeLLM, GroqClient, LLMClient  # noqa: E402
from backend.core.rag.dense_index import Embedder  # noqa: E402
from backend.core.rag.documents import seed_knowledge  # noqa: E402
from backend.core.rag.reranker import Reranker  # noqa: E402
from backend.core.rbac import PermissionDenied  # noqa: E402
from backend.engine import fsm, memory  # noqa: E402
from backend.engine.classifier import classification_history  # noqa: E402
from backend.engine.knowledge import KnowledgeBase  # noqa: E402
from backend.engine.orchestrator import Orchestrator  # noqa: E402
from tests.stage3.fakes import classifier_reply, clarifier_reply  # noqa: E402
from tests.stage4 import fakes as bug_fakes  # noqa: E402
from tests.stage5 import fakes as pm_fakes  # noqa: E402

DEMO_DIR = PROJECT_ROOT / "runtime" / "demo"
DB_PATH = DEMO_DIR / "demo.db"
MODELS = ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
SUFFICIENT = clarifier_reply(sufficient=True, facts={"expected_behaviour": "as described in the request"})


def _bug_script(label: str, steps: list[str]) -> list[str]:
    return [SUFFICIENT, classifier_reply(label, 0.88, "Classified from the request and facts."), *steps]


# Scenario quick-loads: first message, as_of, offline (FakeLLM) replay script, suggested follow-ups.
SCENARIOS: dict[str, dict[str, Any]] = {
    "1 Dashboard total": {"text": bug_fakes.S1_REQUEST, "as_of": date(2026, 12, 13),
                          "script": lambda: _bug_script("bug", bug_fakes.scenario_1()), "next": []},
    "2 AI productivity": {"text": pm_fakes.S2_REQUEST, "as_of": date(2026, 12, 13),
                          "script": lambda: [r for _, _, rs in pm_fakes.scenario_2() for r in rs],
                          "next": [("ops_user", pm_fakes.S2_ANSWER_1), ("ops_user", pm_fakes.S2_ANSWER_2)]},
    "3 Calls after 7 PM": {"text": bug_fakes.S3_REQUEST, "as_of": date(2026, 12, 13),
                           "script": lambda: _bug_script("bug", bug_fakes.scenario_3_before_2027()), "next": []},
    "3 Calls after 7 PM (2027)": {"text": bug_fakes.S3_REQUEST, "as_of": date(2027, 2, 1),
                                  "script": lambda: _bug_script("bug", bug_fakes.scenario_3_from_2027()), "next": []},
    "4 Report export + conflict": {"text": pm_fakes.S4_REQUEST, "as_of": date(2026, 12, 13),
                                   "script": lambda: [r for _, _, rs in pm_fakes.scenario_4_draft() for r in rs]
                                   + [pm_fakes.scenario_4_conflict_reply()],
                                   "next": [("admin", pm_fakes.S4_CONFLICT)]},
    "5 DIWALI50": {"text": bug_fakes.S5_REQUEST, "as_of": date(2026, 12, 13),
                   "script": lambda: _bug_script("bug", bug_fakes.scenario_5()), "next": []},
}

st.set_page_config(page_title="AI Product & Engineering Agent", layout="wide")


@st.cache_resource
def models() -> tuple[Embedder, Reranker]:
    settings = get_settings()
    return Embedder(settings.embedding_model), Reranker(settings.reranker_model)


def connect() -> Any:
    conn = db.connect(DB_PATH)
    db.init_db(conn)
    if conn.execute("SELECT COUNT(*) FROM knowledge_docs").fetchone()[0] == 0:
        seed_knowledge(conn, get_settings().knowledge_dir)
    return conn


settings = get_settings().model_copy(update={"workspaces_dir": DEMO_DIR / "workspaces",
                                             "rag_index_dir": DEMO_DIR / "rag_index"})
conn = connect()
users = {u.role: u for u in auth.seed_demo_users(conn, settings)}
embedder, reranker = models()
knowledge = KnowledgeBase(conn, embedder, settings.rag_index_dir, reranker, settings.reranker_enabled)
state = st.session_state
state.setdefault("fake_llms", {})
state.setdefault("session_id", None)
state.setdefault("next", [])

# ------------------------------------------------------------------ sidebar
with st.sidebar:
    st.header("Demo controls")
    role = st.selectbox("Log in as (role)", list(users), index=0)
    user = users[role]
    as_of = st.date_input("Today (as_of)", value=date(2026, 12, 13))
    offline = st.toggle("Offline demo mode (FakeLLM replay)", value=not settings.has_groq_key,
                        help="Replays recorded LLM answers for the scenario buttons. Tools, tests and DB are real.")
    model = st.selectbox("Groq model", MODELS, index=0, disabled=offline)
    st.info(f"Mode: **{'OFFLINE replay (FakeLLM)' if offline else 'LIVE Groq ' + model}**")

    st.subheader("Scenarios")
    for name, spec in SCENARIOS.items():
        if st.button(name, width="stretch"):
            orch_owner = users["ops_user"]
            sid = int(conn.execute("INSERT INTO sessions (user_id, title) VALUES (?, ?)",
                                   (orch_owner.id, name)).lastrowid)
            set_session_as_of(conn, sid, spec["as_of"], "demo_ui")
            state.session_id = sid
            state.fake_llms[sid] = spec["script"]()
            state.pending_text = (orch_owner.role, spec["text"])
            state.next = list(spec["next"])

    sessions = conn.execute("SELECT id, title, fsm_state FROM sessions ORDER BY id DESC").fetchall()
    if sessions:
        labels = {f"#{s['id']} {s['title'][:30]} [{s['fsm_state']}]": s["id"] for s in sessions}
        current = next((k for k, v in labels.items() if v == state.session_id), list(labels)[0])
        state.session_id = labels[st.selectbox("Session", list(labels), index=list(labels).index(current))]
    if st.button("New empty session"):
        sid = int(conn.execute("INSERT INTO sessions (user_id, title) VALUES (?, ?)", (user.id, "new request")).lastrowid)
        set_session_as_of(conn, sid, as_of, "demo_ui")
        state.session_id = sid


def llm_for(session_id: int | None) -> LLMClient:
    if offline:
        if session_id not in state.fake_llms or not isinstance(state.fake_llms[session_id], FakeLLM):
            replies = state.fake_llms.get(session_id) or []
            state.fake_llms[session_id] = FakeLLM(responses=list(replies), conn=conn, cache_enabled=False)
        llm = state.fake_llms[session_id]
        llm.conn = conn
        return llm
    return GroqClient(settings.model_copy(update={"groq_model": model}), conn=conn)


def session_today(session_id: int | None) -> date:
    row = conn.execute("SELECT as_of FROM sessions WHERE id = ?", (session_id,)).fetchone() if session_id else None
    return date.fromisoformat(row["as_of"]) if row and row["as_of"] else as_of


sid = state.session_id
llm = llm_for(sid)
today = session_today(sid)
bug_agent = BugAgent(conn, llm, knowledge, settings, today=lambda: today)
orchestrator = Orchestrator(conn, llm, knowledge, today=lambda: today, bug_agent=bug_agent, pm_agent=PMAgent(conn, llm))


def send(as_user: auth.User, text: str) -> None:
    with st.spinner("Agent working (investigation and test runs can take ~20 s)..."):
        try:
            orchestrator.handle_message(sid, as_user, text)
        except PermissionDenied as denied:
            st.error(f"RBAC denied: {denied}")


# ------------------------------------------------------------------ main
st.title("Autonomous AI Product & Engineering Agent")
st.caption("guardrail -> RBAC -> memory -> typed RAG -> FSM + LLM -> verifier -> audit")
if sid is None:
    st.write("Pick a scenario in the sidebar, or start a new session.")
    st.stop()

pending = state.pop("pending_text", None)
if pending:
    send(users[pending[0]], pending[1])

session = dict(conn.execute("SELECT * FROM sessions WHERE id = ?", (sid,)).fetchone())
c1, c2, c3, c4 = st.columns(4)
c1.metric("Session", f"#{sid}")
c2.metric("FSM state", session["fsm_state"])
c3.metric("Label", session["classification"] or "-")
c4.metric("as_of", session["as_of"] or str(as_of))

chat, tabs_col = st.columns([1, 1])
with chat:
    for message in memory.get_messages(conn, sid):
        with st.chat_message(message["role"]):
            st.markdown(message["content"])
    for who, text in list(state.next):
        if st.button(f"Send suggested message as {who}: \"{text[:70]}...\"", key=f"next-{text[:20]}"):
            state.next.remove((who, text))
            send(users[who], text)
            st.rerun()
    typed = st.chat_input(f"Message as {role}")
    if typed:
        send(user, typed)
        st.rerun()

with tabs_col:
    t_state, t_evidence, t_work, t_approve, t_audit = st.tabs(
        ["FSM & labels", "Evidence", "PR diff / PRD", "Approvals", "Audit log"])

    with t_state:
        st.write(" -> ".join(fsm.fsm_path(conn, sid)))
        st.dataframe([{"label": h["label"], "confidence": h["confidence"], "rationale": h["rationale"][:150],
                       "previous": h["evidence"].get("previous_label")} for h in classification_history(conn, sid)],
                     width="stretch")

    with t_evidence:
        for round_number in (0, 1):
            for step in journal.load_steps(conn, sid, round_number):
                with st.expander(f"round {round_number} step {step.step}: {step.tool} "
                                 f"{'ok' if step.ok else 'FAILED'} - {step.thought[:80]}"):
                    st.code(json.dumps(step.args, indent=1))
                    st.text(step.output[:3000])
        report = journal.latest_report(conn, sid, "investigation")
        if report:
            st.subheader("Investigation report (verified)")
            st.json(report)
        retrieved = conn.execute("SELECT payload_json FROM audit_logs WHERE session_id = ? AND event_type = 'turn_step' "
                                 "AND payload_json LIKE '%\"retrieve\"%' ORDER BY id DESC LIMIT 1", (sid,)).fetchone()
        if retrieved:
            st.caption(f"RAG docs (last turn): {json.loads(retrieved['payload_json']).get('docs')}")

    with t_work:
        for attempt in journal.load_attempts(conn, sid):
            st.markdown(f"**Attempt {attempt.attempt}**: {attempt.hypothesis} -> `{attempt.test_summary}`")
            if attempt.wrong_assumption:
                st.caption(f"Wrong assumption: {attempt.wrong_assumption}")
            st.code(attempt.diff or "(no diff)", language="diff")
        escalation = journal.latest_report(conn, sid, "escalation")
        if escalation:
            st.subheader("Escalation report")
            st.json(escalation)
        prd = latest_prd(conn, sid)
        if prd:
            versions = [r["version"] for r in conn.execute("SELECT version FROM prd_versions WHERE session_id = ? "
                                                           "ORDER BY version", (sid,))]
            chosen = st.selectbox("PRD version", versions, index=len(versions) - 1)
            row = conn.execute("SELECT content_json FROM prd_versions WHERE session_id = ? AND version = ?",
                               (sid, chosen)).fetchone()
            st.json(json.loads(row["content_json"]))
            st.subheader("Requirement items (full history)")
            st.dataframe([dict(r) for r in conn.execute("SELECT item_key, text, status, source_user, version_added "
                                                         "FROM prd_items WHERE session_id = ? ORDER BY id", (sid,))],
                         width="stretch")
            conflicts = [dict(r) for r in conn.execute("SELECT * FROM prd_conflicts WHERE session_id = ?", (sid,))]
            if conflicts:
                st.subheader("Conflicts")
                st.dataframe(conflicts, width="stretch")

    with t_approve:
        st.caption(f"Acting as **{role}**. Wrong role -> the denial is shown and audited.")
        rows = conn.execute("SELECT * FROM approvals WHERE session_id = ? ORDER BY id", (sid,)).fetchall()
        for row in rows:
            payload = json.loads(row["payload_json"])
            st.markdown(f"**#{row['id']} {row['kind']}** - {row['status']}"
                        + (f" by {row['decided_by']}" if row["decided_by"] else ""))
            if row["kind"] == "config_change":
                st.write(f"{payload['section']}.{payload['key']}: {payload['current_value']} -> {payload['new_value']}")
            if row["status"] != "pending":
                continue
            comment = st.text_input("Comment (required to reject)", key=f"c{row['id']}")
            a, r = st.columns(2)
            try:
                if a.button("Approve", key=f"a{row['id']}"):
                    {"pr": approve_pull_request, "config_change": approve_config_change}.get(
                        row["kind"], lambda c, u, i, *_: approve_prd(c, u, i))(conn, user, row["id"], comment)
                    st.rerun()
                if row["kind"] != "prd" and r.button("Reject", key=f"r{row['id']}"):
                    {"pr": reject_pull_request, "config_change": reject_config_change}[row["kind"]](
                        conn, knowledge, user, row["id"], comment)
                    st.rerun()
            except PermissionDenied as denied:
                st.error(f"RBAC denied: {denied}")
            except Exception as error:  # noqa: BLE001 - show any rule violation to the demo user
                st.error(str(error))
        for conflict in conn.execute("SELECT * FROM prd_conflicts WHERE session_id = ? AND status = 'open'", (sid,)):
            st.markdown(f"**Conflict #{conflict['id']} on {conflict['item_key']}**")
            st.write(f"A (agreed, {conflict['existing_source']}): {conflict['existing_text']}")
            st.write(f"B (new, {conflict['new_source']}): {conflict['new_text']}")
            merged = st.text_input("Merged text (for merge)", key=f"m{conflict['id']}")
            k, t, m = st.columns(3)
            try:
                for column, choice in ((k, "keep_existing"), (t, "take_new"), (m, "merge")):
                    if column.button(choice, key=f"{choice}{conflict['id']}"):
                        resolve_conflict(conn, user, conflict["id"], choice, merged)
                        st.rerun()
            except PermissionDenied as denied:
                st.error(f"RBAC denied: {denied}")
            except ValueError as error:
                st.error(str(error))
        if not rows:
            st.write("No approvals for this session yet.")

    with t_audit:
        audit_rows = [dict(r) for r in conn.execute(
            "SELECT id, actor, event_type, fsm_from, fsm_to, tool_name, model, tokens_in, tokens_out, latency_ms, "
            "est_cost_usd, substr(payload_json, 1, 200) AS payload FROM audit_logs WHERE session_id = ? ORDER BY id DESC",
            (sid,))]
        totals = conn.execute("SELECT COALESCE(SUM(tokens_in),0), COALESCE(SUM(tokens_out),0), COALESCE(SUM(est_cost_usd),0), "
                              "COUNT(*) FROM audit_logs WHERE session_id = ? AND event_type = 'llm_call'", (sid,)).fetchone()
        st.write(f"LLM calls: {totals[3]} | tokens in/out: {totals[0]}/{totals[1]} | est. cost ${totals[2]:.5f}")
        st.dataframe(audit_rows, width="stretch", height=400)
