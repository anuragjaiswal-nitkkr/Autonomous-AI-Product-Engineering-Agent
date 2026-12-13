"""End-to-end scenario runner: THE one end-to-end check for Stages 4-6 (replaces per-stage smoke scripts).

    .\\.venv\\Scripts\\python.exe -u evals\\run_scenarios.py --fake                 # scripted LLM: the stage gate
    .\\.venv\\Scripts\\python.exe -u evals\\run_scenarios.py --live --scenario 1    # real Groq, one scenario
    .\\.venv\\Scripts\\python.exe -u evals\\run_scenarios.py --live --scenario 3 --model openai/gpt-oss-20b

Stage 4 scenarios (each starts from a session Stage 3 already classified, to save LLM quota):
  1   dashboard total     bug -> investigate -> patch + regression test -> full suite -> PR -> AWAITING_APPROVAL
                          (then: ops_user may not approve, engineer approves -> TICKET_OPEN)
  3a  calls after 7 PM    as_of 2026-12-13: reclassified config_or_ops, CLOSED as intended (COMP-001 v1)
  3b  calls after 7 PM    as_of 2027-02-01: config change proposed for ADMIN approval, never applied
  5   DIWALI50            2 failed patches -> ESCALATED (business conflict, both diffs, safe partial fix)
PM agent scenarios (full conversations through the orchestrator):
  2   "We need AI to improve agent productivity": challenged by the clarifier -> new_feature -> PRD v1 ->
      pm_stakeholder approves (ops_user denied) -> 3 feature tickets -> TICKET_OPEN
  4   CSV export PRD agreed; admin adds "mask phone numbers" -> contradicts agreed R2 -> CONFLICT_REVIEW
      (not overwritten) -> pm_stakeholder takes the new position -> PRD v2 -> approved

--fake uses the scripted FakeLLM (tests/stage4/fakes.py) with REAL tools, workspaces and pytest runs; it uses a
fresh database every time. --live uses Groq with the model from settings (GROQ_MODEL) or --model; its database
(runtime/evals/scenarios.db) is kept so the LLM cache makes re-runs cheap. On HTTP 429 the client waits for
the retry-after header (printed as "waiting Ns for rate limit"). Never touches sandbox_app/ or runtime/app.db.
Exit code 1 if any scenario ends differently from what is expected (reported honestly, never hidden).
"""

import argparse
import os
import sys
import time
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any

os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.agents import journal  # noqa: E402
from backend.agents.bug_agent import BugAgent  # noqa: E402
from backend.agents.pm_agent import PMAgent, approve_prd, current_items, latest_prd, resolve_conflict  # noqa: E402
from backend.engine.orchestrator import Orchestrator  # noqa: E402
from backend.agents.review import approve_pull_request  # noqa: E402
from backend.core import auth, db  # noqa: E402
from backend.core.config import PROJECT_ROOT, get_settings  # noqa: E402
from backend.core.llm import FakeLLM, GroqClient, LLMClient  # noqa: E402
from backend.core.rag.documents import seed_knowledge  # noqa: E402
from backend.core.rbac import PermissionDenied  # noqa: E402
from backend.engine import fsm  # noqa: E402
from backend.engine.classifier import classification_history  # noqa: E402
from backend.engine.knowledge import KnowledgeBase  # noqa: E402
from tests.stage4 import fakes  # noqa: E402
from tests.stage4.conftest import SANDBOX_DIR, start_session, tree_hash  # noqa: E402
from tests.stage5 import fakes as pm_fakes  # noqa: E402

EVAL_DIR = PROJECT_ROOT / "runtime" / "evals"
TODAY = date(2026, 12, 13)


class Scenario:
    def __init__(self, key: str, title: str, request: str, as_of: date, expected_state: str,
                 script: Callable[[], list[str]]) -> None:
        self.key, self.title, self.request, self.as_of = key, title, request, as_of
        self.expected_state, self.script = expected_state, script


SCENARIOS = [
    Scenario("1", "Scenario 1: dashboard total", fakes.S1_REQUEST, TODAY, "AWAITING_APPROVAL", fakes.scenario_1),
    Scenario("3a", "Scenario 3: calls after 7 PM (as_of 2026-12-13)", fakes.S3_REQUEST, date(2026, 12, 13),
             "CLOSED", fakes.scenario_3_before_2027),
    Scenario("3b", "Scenario 3: calls after 7 PM (as_of 2027-02-01)", fakes.S3_REQUEST, date(2027, 2, 1),
             "AWAITING_APPROVAL", fakes.scenario_3_from_2027),
    Scenario("5", "Scenario 5: DIWALI50", fakes.S5_REQUEST, TODAY, "ESCALATED", fakes.scenario_5),
]


def say(message: str) -> None:
    print(f"    {message}", flush=True)


def rate_limit_sleep(seconds: float) -> None:
    print(f"    waiting {seconds:.0f}s for rate limit", flush=True)
    time.sleep(seconds)


def usage(conn: Any, session_id: int) -> dict[str, float]:
    row = conn.execute(
        "SELECT COUNT(*), COALESCE(SUM(tokens_in), 0), COALESCE(SUM(tokens_out), 0), "
        "COALESCE(SUM(latency_ms), 0), COALESCE(SUM(est_cost_usd), 0) FROM audit_logs "
        "WHERE session_id = ? AND event_type = 'llm_call'", (session_id,)).fetchone()
    tools = conn.execute("SELECT COUNT(*), COALESCE(SUM(latency_ms), 0) FROM audit_logs "
                         "WHERE session_id = ? AND event_type = 'tool_call'", (session_id,)).fetchone()
    return {"llm_calls": row[0], "tokens_in": row[1], "tokens_out": row[2], "llm_s": row[3] / 1000,
            "cost_usd": row[4], "tool_calls": tools[0], "tool_s": tools[1] / 1000}


def run_one(scenario: Scenario, conn: Any, knowledge: KnowledgeBase, settings: Any, users: dict,
            live: bool) -> tuple[bool, dict[str, Any]]:
    print(f"\n=== {scenario.title} ===\n  request: {scenario.request}", flush=True)
    llm: LLMClient = (GroqClient(settings, conn=conn, sleep=rate_limit_sleep) if live
                      else FakeLLM(responses=scenario.script(), conn=conn, cache_enabled=False))
    agent = BugAgent(conn, llm, knowledge, settings, today=lambda: TODAY, progress=say)
    session_id = start_session(conn, users["ops_user"], scenario.request, as_of=scenario.as_of)
    started = time.perf_counter()
    result = agent.run(session_id)
    wall = time.perf_counter() - started

    print(f"  final state: {result.fsm_state} (expected {scenario.expected_state})")
    print(f"  message: {result.message[:400]}")
    report = journal.latest_report(conn, session_id, "investigation")
    if report:
        print(f"  report: action={report['recommended_action']} confidence={report['confidence']} "
              f"policy={report['is_intentional_policy']} {report['policy_refs']} flags={report['flags']}")
        for hypothesis in report.get("hypotheses_tried", []):
            print(f"    hypothesis: {hypothesis}")
    labels = [h["label"] for h in classification_history(conn, session_id)]
    print(f"  labels: {' -> '.join(labels)}   FSM: {' -> '.join(fsm.fsm_path(conn, session_id)[3:])}")
    for attempt in journal.load_attempts(conn, session_id):
        print(f"  attempt {attempt.attempt}: {attempt.test_summary}; diff {len(attempt.diff.splitlines())} lines"
              + (f"; wrong assumption: {attempt.wrong_assumption[:120]}" if attempt.wrong_assumption else ""))
    escalation = journal.latest_report(conn, session_id, "escalation")
    if escalation and escalation.get("conflict_type"):
        partial = escalation.get("safe_partial_fix")
        print(f"  escalation: {escalation['conflict_type']}; owners {escalation['suggested_owners']}; "
              f"safe partial fix: {partial['tests'] if partial else 'none'}")
    for row in conn.execute("SELECT id, kind, status FROM approvals WHERE session_id = ?", (session_id,)):
        print(f"  approval #{row['id']}: {row['kind']} ({row['status']})")

    ok = result.fsm_state == scenario.expected_state
    if ok and scenario.key == "1" and result.approval_id:
        try:
            approve_pull_request(conn, users["ops_user"], result.approval_id)
            ok = False
            print("  [FAIL] ops_user was allowed to approve the PR")
        except PermissionDenied:
            print("  ops_user approval -> denied (RBAC)")
        review = approve_pull_request(conn, users["engineer"], result.approval_id, "approved in eval run")
        print(f"  engineer approval -> {review.fsm_state}: {review.message}")
        ok = ok and review.fsm_state == "TICKET_OPEN"

    stats = {**usage(conn, session_id), "wall_s": wall, "steps": len(journal.load_steps(conn, session_id, 0)),
             "state": result.fsm_state, "ok": ok}
    print(f"  audit: {stats['steps']} investigation steps, {stats['tool_calls']} tool calls, "
          f"{stats['llm_calls']} LLM calls, {stats['tokens_in']}+{stats['tokens_out']} tokens, "
          f"LLM {stats['llm_s']:.1f}s, total {wall:.1f}s, est ${stats['cost_usd']:.5f}")
    print(f"  [{'PASS' if ok else 'DIFFERENT FROM EXPECTED'}] {scenario.key}")
    return ok, stats


def run_pm(key: str, conn: Any, knowledge: KnowledgeBase, settings: Any, users: dict,
           live: bool) -> tuple[bool, dict[str, Any]]:
    title = {"2": "Scenario 2: vague AI request -> PRD", "4": "Scenario 4: PRD conflict between stakeholders"}[key]
    turns = pm_fakes.scenario_2() if key == "2" else pm_fakes.scenario_4_draft()
    extra = [] if key == "2" else [pm_fakes.scenario_4_conflict_reply()]
    replies = [r for _role, _text, rs in turns for r in rs] + extra
    llm: LLMClient = (GroqClient(settings, conn=conn, sleep=rate_limit_sleep) if live
                      else FakeLLM(responses=replies, conn=conn, cache_enabled=False))
    orchestrator = Orchestrator(conn, llm, knowledge, today=lambda: TODAY, pm_agent=PMAgent(conn, llm))
    print(f"\n=== {title} ===", flush=True)
    started = time.perf_counter()
    session_id = orchestrator.create_session(users[turns[0][0]], turns[0][1][:50])
    result = None
    for role, text, _ in turns:
        print(f"  {role}: {text}")
        result = orchestrator.handle_message(session_id, users[role], text)
        print(f"  agent [{result.fsm_state}]: {result.reply[:500]}")
    ok = result is not None and result.fsm_state == "AWAITING_APPROVAL"

    def approve() -> str:
        approval = conn.execute("SELECT id FROM approvals WHERE session_id = ? AND status = 'pending' ORDER BY id DESC",
                                (session_id,)).fetchone()
        try:
            approve_prd(conn, users["ops_user"], approval["id"])
            print("  [FAIL] ops_user approved a PRD")
        except PermissionDenied:
            print("  ops_user PRD approval -> denied (RBAC)")
        return approve_prd(conn, users["pm_stakeholder"], approval["id"]).fsm_state

    if ok:
        state = approve()
        print(f"  pm_stakeholder approval -> {state}; tickets: "
              f"{[r['title'][:60] for r in conn.execute('SELECT title FROM tickets WHERE session_id = ?', (session_id,))]}")
        ok = state == "TICKET_OPEN"
    if ok and key == "4":
        print(f"  admin: {pm_fakes.S4_CONFLICT}")
        reply = orchestrator.handle_message(session_id, users["admin"], pm_fakes.S4_CONFLICT)
        print(f"  agent [{reply.fsm_state}]: {reply.reply[:400]}")
        ok = reply.fsm_state == "CONFLICT_REVIEW"
        if ok:
            conflict = conn.execute("SELECT id FROM prd_conflicts WHERE session_id = ? AND status = 'open'",
                                    (session_id,)).fetchone()
            print(f"  pm_stakeholder resolves -> {resolve_conflict(conn, users['pm_stakeholder'], conflict['id'], 'take_new').message}")
            ok = approve() == "TICKET_OPEN"
    prd = latest_prd(conn, session_id)
    if prd:
        print(f"  PRD v{prd[0]}: {prd[1]['title']}; items: "
              f"{[(i['item_key'], i['status']) for i in current_items(conn, session_id)]}")
    stats = {**usage(conn, session_id), "wall_s": time.perf_counter() - started, "steps": 0,
             "state": fsm.current_state(conn, session_id), "ok": ok}
    print(f"  [{'PASS' if ok else 'DIFFERENT FROM EXPECTED'}] {key}")
    return ok, stats


def main() -> int:
    parser = argparse.ArgumentParser(description="End-to-end scenario runner")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--fake", action="store_true", help="scripted FakeLLM (the stage gate)")
    mode.add_argument("--live", action="store_true", help="real Groq LLM")
    parser.add_argument("--scenario", choices=["1", "2", "3", "4", "5"], help="run only this scenario (3 = both dates)")
    parser.add_argument("--limit", type=int, help="run at most N scenario runs")
    parser.add_argument("--model", help="Groq model for this run, e.g. openai/gpt-oss-20b (default: GROQ_MODEL)")
    args = parser.parse_args()
    sys.stdout.reconfigure(line_buffering=True)

    settings = get_settings()
    updates: dict[str, Any] = {"workspaces_dir": EVAL_DIR / "workspaces", "rag_index_dir": EVAL_DIR / "rag_index"}
    if args.model:
        updates["groq_model"] = args.model
    settings = settings.model_copy(update=updates)
    if args.live and not settings.has_groq_key:
        print("GROQ_API_KEY is not set: use --fake")
        return 1

    EVAL_DIR.mkdir(parents=True, exist_ok=True)
    db_path = EVAL_DIR / ("scenarios_fake.db" if args.fake else "scenarios.db")
    if args.fake:
        db_path.unlink(missing_ok=True)
    conn = db.connect(db_path)
    db.init_db(conn)
    users = {u.role: u for u in auth.seed_demo_users(conn, settings)}
    seed_knowledge(conn, settings.knowledge_dir)
    knowledge = KnowledgeBase.from_settings(conn, settings)

    keys = [k for k in ("1", "2", "3a", "3b", "4", "5") if args.scenario is None or k.startswith(args.scenario)]
    keys = keys[:args.limit]
    chosen = [s for s in SCENARIOS if s.key in keys]
    print(f"LLM: {'Groq ' + settings.groq_model if args.live else 'scripted FakeLLM'}; "
          f"scenarios: {keys}; database {db_path.name}")
    sandbox_before = tree_hash(SANDBOX_DIR)
    results = {}
    for key in keys:
        bug = next((s for s in chosen if s.key == key), None)
        results[key] = (run_one(bug, conn, knowledge, settings, users, args.live) if bug
                        else run_pm(key, conn, knowledge, settings, users, args.live))
    unchanged = tree_hash(SANDBOX_DIR) == sandbox_before

    print("\n=== Summary ===")
    print(f"  {'scenario':<9}{'result':<8}{'final state':<19}{'steps':>6}{'LLM':>5}{'tokens':>9}{'time s':>8}{'cost $':>10}")
    for key, (ok, s) in results.items():
        print(f"  {key:<9}{'PASS' if ok else 'DIFF':<8}{s['state']:<19}{s['steps']:>6}{s['llm_calls']:>5}"
              f"{s['tokens_in'] + s['tokens_out']:>9}{s['wall_s']:>8.1f}{s['cost_usd']:>10.5f}")
    print(f"  sandbox_app/ unchanged: {unchanged}")
    conn.close()
    return 0 if unchanged and all(ok for ok, _ in results.values()) else 1


if __name__ == "__main__":
    sys.exit(main())
