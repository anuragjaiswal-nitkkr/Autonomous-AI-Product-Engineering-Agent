"""Streamlit demo UI, in one of two modes (UI_MODE in .env, see README "Streamlit UI"):

    direct (default)  the agent runs inside this Streamlit process (ui/direct_client.py); no API needed.
                      Database runtime/demo/demo.db; the bug agent works on runtime/demo/workspaces/.
    api               every action goes through the FastAPI server at API_BASE_URL (ui/api_client.py):
                      JWT login, background turns polled until done. The orchestrator and the database are
                      never imported in this mode.

    PUBLIC_DEMO=true  the public website: direct mode, recorded answers only, separate data for every visitor,
                      one agent run at a time (ui/demo.py). Overrides UI_MODE; a banner shows that it is on.

    streamlit run ui/app.py

Only setup_direct() / setup_api() / setup_public_demo() know the mode. Everything else uses the AgentClient interface
(ui/client_base.py), so the screens are identical in both modes, and so are the view rules and RBAC
(both modes run the API's own route code). Sidebar: who you are, "today" (as_of), LLM mode, scenarios,
sessions. Main: chat + tabs for the FSM, evidence, PR diff / PRD, approvals and the audit log.
"""

import json
import sys
from collections.abc import Callable
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

import streamlit as st

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.core.config import PROJECT_ROOT, get_settings  # noqa: E402  (settings only, no database)
from tests.stage4 import fakes as bug_fakes  # noqa: E402  (the demo scenario messages)
from tests.stage5 import fakes as pm_fakes  # noqa: E402
from ui.client_base import JSON, AgentClient, ClientError, turn_problem  # noqa: E402

DEMO_DIR = PROJECT_ROOT / "runtime" / "demo"
MODELS = ["openai/gpt-oss-120b", "openai/gpt-oss-20b"]
DEC_13 = date(2026, 12, 13)

# Scenario quick-loads: first message, as_of, suggested follow-ups (user, text). Started by ops_user, as in
# the demo script. Replay mode has recorded answers for exactly these conversations.
SCENARIOS: dict[str, dict[str, Any]] = {
    "1 Dashboard total": {"text": bug_fakes.S1_REQUEST, "as_of": DEC_13, "next": []},
    "2 AI productivity": {"text": pm_fakes.S2_REQUEST, "as_of": DEC_13,
                          "next": [("ops_user", pm_fakes.S2_ANSWER_1), ("ops_user", pm_fakes.S2_ANSWER_2)]},
    "3 Calls after 7 PM": {"text": bug_fakes.S3_REQUEST, "as_of": DEC_13, "next": []},
    "3 Calls after 7 PM (2027)": {"text": bug_fakes.S3_REQUEST, "as_of": date(2027, 2, 1), "next": []},
    "4 Report export + conflict": {"text": pm_fakes.S4_REQUEST, "as_of": DEC_13,
                                   "next": [("admin", pm_fakes.S4_CONFLICT)]},
    "5 DIWALI50": {"text": bug_fakes.S5_REQUEST, "as_of": DEC_13, "next": []},
}

# Offered only once PRD v1 is approved: the scenario shows how a change to an AGREED requirement is handled.
AFTER_PRD_APPROVAL = {pm_fakes.S4_CONFLICT}
APPROVE_FIRST_HINT = ("**Next step:** approve PRD v1 as pm_stakeholder (Approvals tab). Then the admin's message appears "
                      "here, to show how a change to an agreed requirement is handled.")

ClientFor = Callable[[str], AgentClient]

settings = get_settings()
st.set_page_config(page_title="AI Product & Engineering Agent", layout="wide")
state = st.session_state
state.setdefault("session_id", None)
state.setdefault("next", {})              # session_id -> suggested messages not sent yet
state.setdefault("pending_turn", None)    # a turn still running when polling hit the time limit
state.setdefault("notices", [])           # (kind, text) to show after st.rerun()
state.setdefault("logins", {})            # api mode: username -> JWT. Kept only here; never shown or logged.


def notify(kind: str, text: str) -> None:
    state.notices.append((kind, text))


# ------------------------------------------------------------------ mode setup (the only mode-aware code)
@st.cache_resource
def direct_backend() -> Any:
    """Built once per Streamlit server. Imports the backend, so it is only called in direct mode."""
    from backend.core.rag.dense_index import Embedder
    from backend.core.rag.reranker import Reranker
    from ui.direct_client import DirectBackend
    demo = settings.model_copy(update={"app_db_path": DEMO_DIR / "demo.db", "workspaces_dir": DEMO_DIR / "workspaces",
                                       "rag_index_dir": DEMO_DIR / "rag_index"})
    demo.app_db_path.parent.mkdir(parents=True, exist_ok=True)
    return DirectBackend(demo, Embedder(demo.embedding_model), Reranker(demo.reranker_model),
                         now=lambda: datetime.now(timezone.utc))   # an entry point: the real clock is read here


@st.cache_resource
def demo_visitors() -> Any:
    """Built once per Streamlit server and shared; every visitor's data is kept apart inside it."""
    from backend.core.rag.dense_index import Embedder
    from backend.core.rag.reranker import Reranker
    from ui.demo import DemoVisitors
    return DemoVisitors(settings, Embedder(settings.embedding_model), Reranker(settings.reranker_model),
                        now=lambda: datetime.now(timezone.utc), visitors_dir=DEMO_DIR / "visitors")


def setup_public_demo() -> tuple[str | None, ClientFor, list[str], JSON]:
    from ui.demo import EXPIRED_TEXT
    visitors = demo_visitors()
    visitor = state.get("visitor")            # this browser session's own database and workspaces
    if visitor is None or not visitors.touch(visitor.id):
        if visitor is not None:               # the tab stayed open, but the idle data was cleaned up
            state.session_id, state.next, state.notices = None, {}, [("info", EXPIRED_TEXT)]
        visitor = state.visitor = visitors.open()
    with st.sidebar:                          # no live option and no model choice here
        username = st.selectbox("Log in as (demo user)", list(visitor.backend.users), index=0)

    def client_for(name: str) -> AgentClient:
        return visitors.client(visitor, name)

    return username, client_for, list(visitor.backend.users), client_for(username).info()


def setup_direct() -> tuple[str | None, ClientFor, list[str], JSON]:
    from ui.direct_client import DirectClient
    backend = direct_backend()
    with st.sidebar:
        username = st.selectbox("Log in as (demo user)", list(backend.users), index=0)
        offline = st.toggle("Offline demo mode (FakeLLM replay)", value=not settings.has_groq_key,
                            help="Replays recorded LLM answers for the scenario buttons. Tools, tests and DB are real.")
        model = st.selectbox("Groq model", MODELS, index=0, disabled=offline)
    services = backend.services(offline, model)

    def client_for(name: str) -> AgentClient:
        return DirectClient(services, backend.users[name])

    return username, client_for, list(backend.users), client_for(username).info()


@st.cache_resource
def http_client() -> Any:
    import httpx
    return httpx.Client(timeout=15.0)


def setup_api() -> tuple[str | None, ClientFor, list[str], JSON]:
    from ui.api_client import ApiClient

    def client(username: str = "", token: str | None = None) -> ApiClient:
        return ApiClient(settings.api_base_url, username, token, http=http_client(),
                         timeout_s=settings.ui_turn_timeout_seconds)

    def client_for(name: str) -> AgentClient:
        if name not in state.logins:
            raise ClientError("not_logged_in", f"Log in as {name} first (sidebar) to do this.")
        return client(name, state.logins[name])

    try:
        server = client().info()                  # GET /health: is the API up, live or replay?
    except ClientError as error:
        st.title("Autonomous AI Product & Engineering Agent")
        st.error(error.message)
        st.stop()
    with st.sidebar:
        with st.form("login", clear_on_submit=True):
            st.caption(f"Log in to the API at {settings.api_base_url} (demo users: see README)")
            name = st.text_input("Username")
            password = st.text_input("Password", type="password")
            if st.form_submit_button("Log in") and name:
                try:
                    state.logins[name] = client().login(name, password)["access_token"]
                    state.acting = name                  # the user who just logged in acts from now on
                except ClientError as error:
                    st.error(error.message)
        names = list(state.logins)
        username = None
        if names:
            index = names.index(state.acting) if state.get("acting") in names else 0
            username = state.acting = st.selectbox("Acting as (logged in)", names, index=index)
        if username and st.button("Log out"):
            state.logins.pop(username, None)
            st.rerun()
        st.toggle("Offline demo mode (FakeLLM replay)", value=server["llm_mode"] == "replay", disabled=True,
                  help="In api mode the API server decides live or replay (API_LLM_MODE). Restart it to change.")
    return username, client_for, list(state.logins), server


if settings.public_demo:
    setup = setup_public_demo
else:
    setup = setup_api if settings.ui_mode == "api" else setup_direct
acting, client_for, available, info = setup()
public_demo = bool(info.get("public_demo"))
if public_demo:
    st.warning("**PUBLIC DEMO MODE IS ON.** The AI answers are **recorded**, not generated live. The agent's "
               "tools, database queries, code patches and test runs are **real** and run on this server now. "
               "Other visitors cannot see your sessions. Your data is deleted after 2 hours without use, and "
               "reloading the page starts fresh.", icon=":material/public:")


def do(username: str, work: Callable[[AgentClient], Any]) -> Any:
    """An action (send, decide, resolve): on failure, remember the message for after st.rerun()."""
    try:
        return work(client_for(username))
    except ClientError as error:
        if error.code == "login_expired":
            state.logins.pop(username, None)       # api mode: the token is useless now; log in again
        notify("error", error.message)
        return None


def read(work: Callable[[AgentClient], Any]) -> Any:
    """A read for the current screen, as the acting user: on failure, show the message right here."""
    assert acting is not None
    try:
        return work(client_for(acting))
    except ClientError as error:
        if error.code == "login_expired":
            state.logins.pop(acting, None)
        st.warning(error.message)
        return None


def report_turn(turn: JSON | None, username: str) -> None:
    if turn is None:
        return
    still_running = turn["status"] in ("queued", "running")
    if still_running:          # polling hit the time limit: never resend; the screen offers "Check again"
        state.pending_turn = {"session_id": turn["session_id"], "turn_id": turn["id"], "username": username}
    problem = turn_problem(turn, public_demo)
    if problem:
        notify("warning" if still_running else "error", problem)


def send_message(username: str, session_id: int, text: str) -> None:
    progress = st.empty()
    # Public demo: the message may have to wait for another visitor's run. Until it is really sent it stays in
    # the suggested messages, so it is not lost if the wait is interrupted. (Never in api mode: there an
    # interrupted poll means the message WAS sent, and it must not be sent twice.)
    unsent = state.next.setdefault(session_id, []) if public_demo else []
    unsent.insert(0, (username, text))

    def send(client: AgentClient) -> JSON:
        try:
            turn = client.send(session_id, text, progress=progress.info)
        except ClientError as error:
            if error.code != "busy":
                unsent.remove((username, text))
            raise
        unsent.remove((username, text))
        return turn

    turn = do(username, send)
    progress.empty()
    report_turn(turn, username)


def decide(approval_id: int, decision: str, comment: str) -> None:
    assert acting is not None
    progress = st.empty()
    result = do(acting, lambda c: c.decide(approval_id, decision, comment, progress=progress.info))
    progress.empty()
    if result:
        notify("success", result["message"])
        report_turn(result.get("turn_result"), acting)
    st.rerun()


# ------------------------------------------------------------------ sidebar (both modes)
LLM_TEXT = {"replay": "OFFLINE replay (recorded answers)", "live": "LIVE Groq", "unavailable": "no LLM configured"}
with st.sidebar:
    st.info(f"UI mode: **{info['ui_mode']}** | LLM: **{LLM_TEXT.get(info['llm_mode'], info['llm_mode'])}"
            f"{' ' + info['model'] if info['model'] else ''}**"
            + (" (chosen by the API server)" if info["ui_mode"] == "api" else ""))
if acting is None:                                     # api mode, nobody logged in yet
    st.title("Autonomous AI Product & Engineering Agent")
    st.info("Log in with a demo user in the sidebar (usernames and passwords: README, Demo users).")
    st.stop()
with st.sidebar:
    as_of = st.date_input("Today (as_of) for new sessions", value=DEC_13)

    st.subheader("Scenarios")
    st.caption("Each starts a NEW session as ops_user.")
    for name, spec in SCENARIOS.items():
        if st.button(name, width="stretch"):
            created = do("ops_user", lambda c, n=name, s=spec: c.create_session(n, s["as_of"]))
            if created:
                state.session_id = created["id"]
                state.next[created["id"]] = list(spec["next"])
                state.pending_send = ("ops_user", created["id"], spec["text"])

    sessions = read(lambda c: c.list_sessions()) or []       # only the sessions this user may view
    options: dict[str, int | None] = {"(new session)": None}
    options.update({f"#{s['id']} {s['title'][:30]} [{s['fsm_state']}]": s["id"] for s in sessions})
    ids = list(options.values())
    if state.session_id not in ids:
        st.warning(f"Session #{state.session_id} is private: {acting} may not view it.")
        state.session_id = None
    chosen = st.selectbox("Session", list(options), index=ids.index(state.session_id))
    state.session_id = options[chosen]

# ------------------------------------------------------------------ main
title, new_button = st.columns([5, 1])
title.title("Autonomous AI Product & Engineering Agent")
title.caption("guardrail -> RBAC -> memory -> typed RAG -> FSM + LLM -> verifier -> audit")
if new_button.button("New session", type="primary", help="Start a fresh session, so a new problem is "
                                                         "never added to the current one"):
    state.session_id = None
    st.rerun()
for kind, text in state.notices:
    getattr(st, kind)(text)
state.notices = []

pending_send = state.pop("pending_send", None)
if pending_send:                                       # a scenario button was clicked
    send_message(*pending_send)
    st.rerun()

sid = state.session_id
if sid is None:
    st.info(f"**New session.** Describe the problem below as **{acting}**. It starts a NEW session "
            f"(as_of {as_of}), or pick a scenario / an existing session in the sidebar.")
    typed = st.chat_input(f"New problem as {acting}")
    if typed:
        created = do(acting, lambda c: c.create_session(typed[:60], as_of))
        if created:
            state.session_id = created["id"]
            send_message(acting, created["id"], typed)
        st.rerun()
    st.stop()

session = read(lambda c: c.session(sid))
if session is None:
    st.stop()
c1, c2, c3, c4 = st.columns(4)
c1.metric("Session", f"#{sid} ({session['owner']})")
c2.metric("FSM state", session["fsm_state"])
c3.metric("Label", session["classification"] or "-")
c4.metric("as_of", session["as_of"] or "real today")

pending = state.pending_turn if state.pending_turn and state.pending_turn["session_id"] == sid else None
if pending:
    note, check = st.columns([4, 1])
    note.warning(f"Turn #{pending['turn_id']} is still running on the server. It was NOT sent again.")
    if check.button("Check again"):
        turn = do(pending["username"], lambda c: c.turn(sid, pending["turn_id"]))
        if turn and turn["status"] in ("done", "failed"):
            state.pending_turn = None
            problem = turn_problem(turn)
            if problem:
                notify("error", problem)
            else:
                notify("success", f"Turn #{turn['id']} finished.")
        elif turn:
            notify("info", f"Turn #{turn['id']} is still {turn['status']}.")
        st.rerun()

chat, tabs_col = st.columns([1, 1])
with chat:
    for message in session["messages"]:
        with st.chat_message(message["role"]):
            st.markdown(message["content"])
    for i, (who, text) in enumerate(list(state.next.get(sid, []))):
        if text in AFTER_PRD_APPROVAL:
            if any(message["content"] == text for message in session["messages"]):
                continue                                  # somebody already typed it
            if session["fsm_state"] != "TICKET_OPEN":     # TICKET_OPEN = the PRD is approved
                st.info(APPROVE_FIRST_HINT)
                continue
        missing = "" if who in available else f" (log in as {who} first)"
        if st.button(f"Send suggested message as {who}: \"{text[:70]}...\"{missing}", key=f"next-{sid}-{i}",
                     disabled=bool(missing or pending)):
            state.next[sid].remove((who, text))
            send_message(who, sid, text)
            st.rerun()
    typed = st.chat_input(f"Message as {acting}", disabled=bool(pending))
    if typed:
        send_message(acting, sid, typed)
        st.rerun()

with tabs_col:
    t_state, t_evidence, t_work, t_approve, t_audit = st.tabs(
        ["FSM & labels", "Evidence", "PR diff / PRD", "Approvals", "Audit log"])

    with t_state:
        st.write(" -> ".join(session["fsm_path"]))
        st.dataframe([{"label": h["label"], "confidence": h["confidence"], "rationale": (h["rationale"] or "")[:150],
                       "previous": h["previous_label"]} for h in session["labels"]], width="stretch")

    with t_evidence:
        # one function (journal.evidence_view) serves both modes, so they always show the same evidence
        evidence = read(lambda c: c.evidence(sid))
        if evidence:
            for step in evidence["steps"]:
                with st.expander(f"round {step['round']} step {step['step']}: {step['tool']} "
                                 f"{'ok' if step['ok'] else 'FAILED'} - {step['thought'][:80]}"):
                    st.code(json.dumps(step["args"], indent=1))
                    st.text(step["output"][:3000])
            if evidence["report"]:
                st.subheader("Investigation report (verified)")
                st.json(evidence["report"])
            if evidence["rag_docs"]:
                st.caption(f"RAG docs (last turn): {evidence['rag_docs']}")

    with t_work:
        patches = read(lambda c: c.patches(sid))
        if patches:
            for attempt in patches["attempts"]:
                st.markdown(f"**Attempt {attempt['attempt']}**: {attempt['hypothesis']} -> `{attempt['test_summary']}`")
                if attempt["wrong_assumption"]:
                    st.caption(f"Wrong assumption: {attempt['wrong_assumption']}")
                st.code(attempt["diff"] or "(no diff)", language="diff")
            if patches["escalation"]:
                st.subheader("Escalation report")
                st.json(patches["escalation"])
        prd = read(lambda c: c.prd(sid))
        if prd and prd["versions"]:
            versions = {v["version"]: v for v in prd["versions"]}
            chosen_version = st.selectbox("PRD version", list(versions), index=len(versions) - 1)
            st.json(versions[chosen_version]["content"])
            st.subheader("Requirement items (full history)")
            st.dataframe([{k: i[k] for k in ("item_key", "text", "status", "source_user", "version_added")}
                          for i in prd["items"]], width="stretch")
            if prd["conflicts"]:
                st.subheader("Conflicts")
                st.dataframe(prd["conflicts"], width="stretch")

    with t_approve:
        st.caption(f"Acting as **{acting}**. Wrong role -> the denial is shown and audited.")
        rows = read(lambda c: c.approvals(sid)) or []
        for row in rows:
            payload = row["payload"]
            version = f" v{payload['version']}" if row["kind"] == "prd" else ""
            st.markdown(f"**#{row['id']} {row['kind']}{version}** - {row['status']}"
                        + (f" by {row['decided_by']}" if row["decided_by"] else ""))
            if row["kind"] == "config_change":
                st.write(f"{payload['section']}.{payload['key']}: {payload['current_value']} -> {payload['new_value']}")
            if row["kind"] == "pr" and payload.get("diff"):
                with st.expander("PR diff"):
                    st.code(payload["diff"], language="diff")
            blocked = row["blocked_reason"]          # the server's own rule: an old version or an open conflict
            if blocked:
                st.caption(f"Cannot be approved: {blocked}.")
            if row["status"] != "pending":
                continue
            comment = st.text_input("Comment (required to reject)", key=f"c{row['id']}")
            approve_col, reject_col = st.columns(2)
            if approve_col.button("Approve", key=f"a{row['id']}", disabled=bool(pending or blocked)):
                decide(row["id"], "approve", comment)
            if row["kind"] == "prd":          # the API answers 501 for this: do not offer a button that always fails
                reject_col.button("Reject", key=f"r{row['id']}", disabled=True, help="PRD rejection is not built yet")
                reject_col.caption("PRD rejection is not built yet")
            elif reject_col.button("Reject", key=f"r{row['id']}", disabled=bool(pending)):
                decide(row["id"], "reject", comment)
        for conflict in (prd or {}).get("conflicts", []):
            if conflict["status"] != "open":
                continue
            st.markdown(f"**Conflict #{conflict['id']} on {conflict['item_key']}**")
            st.write(f"A ({conflict['existing_status']}, {conflict['existing_source']}): {conflict['existing_text']}")
            st.write(f"B (new, {conflict['new_source']}): {conflict['new_text']}")
            merged = st.text_input("Merged text (for merge)", key=f"m{conflict['id']}")
            for column, choice in zip(st.columns(3), ("keep_existing", "take_new", "merge")):
                if column.button(choice, key=f"{choice}{conflict['id']}"):
                    result = do(acting, lambda c, i=conflict["id"], ch=choice: c.resolve(i, ch, merged))
                    if result:
                        notify("success", result["message"])
                    st.rerun()
        if not rows:
            st.write("No approvals for this session yet.")

    with t_audit:
        audit_rows = read(lambda c: c.audit(sid))   # engineer / admin only (RBAC view_audit), in both modes
        if audit_rows is not None:
            llm_calls = [r for r in audit_rows if r["event_type"] == "llm_call"]
            st.write(f"LLM calls: {len(llm_calls)} | tokens in/out: {sum(r['tokens_in'] or 0 for r in llm_calls)}/"
                     f"{sum(r['tokens_out'] or 0 for r in llm_calls)} | est. cost "
                     f"${sum(r['est_cost_usd'] or 0 for r in llm_calls):.5f}"
                     + (" (latest 500 events)" if len(audit_rows) == 500 else ""))
            st.dataframe([{**{k: r[k] for k in ("id", "actor", "event_type", "fsm_from", "fsm_to", "tool_name",
                                                 "model", "tokens_in", "tokens_out", "latency_ms", "est_cost_usd")},
                           "payload": json.dumps(r["payload"])[:200] if r["payload"] else None} for r in audit_rows],
                         width="stretch", height=400)
