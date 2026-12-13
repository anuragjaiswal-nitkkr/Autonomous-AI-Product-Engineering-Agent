"""Classification evaluation with the REAL LLM: does the full engine (clarifier + classifier) pick the right label?

    .\\.venv\\Scripts\\python.exe -m evals.classification_eval                # test split (the reported numbers)
    .\\.venv\\Scripts\\python.exe -m evals.classification_eval --split dev    # dev split (allowed for tuning)
    .\\.venv\\Scripts\\python.exe -m evals.classification_eval --limit 3      # quick check

Cases live in evals/data/classification_cases.json, split into dev (~10) and test (~20).
Prompts may be tuned on dev, NEVER on test: the test split stays an honest estimate of unseen requests
(the same idea as splitting by identity, not by image, so no person appears in both train and test).

Each case is a real conversation through Orchestrator.handle_message(). A simulated user answers every
clarifying question from the case's scripted answers, looked up by the question's fact key; a question about
any other key gets the answers not given yet ("That's all I know." when none are left).

Reported on the chosen split:
    accuracy, per-class precision/recall, confusion matrix,
    avg clarification turns (assistant replies that asked questions),
    redundant questions asked (fact key already answered or already known) -> should be 0,
    repeat questions the guard dropped (already known / already asked: the LLM tried, Python refused),
    avg LLM tokens / LLM latency / wall time per case.
Responses are cached in runtime/evals/classification_eval.db, so a re-run costs no tokens.
If the LLM is unavailable (rate limits on both models) the turn is resent after a wait; the resent message
then appears twice in that session's transcript.
Results go to evals/results/classification_eval.json under the split's name (dev and test kept side by side).
"""

import argparse
import json
import sqlite3
import sys
import time
from collections import Counter
from datetime import date
from typing import Any

from backend.core import auth, db
from backend.core.config import PROJECT_ROOT, Settings
from backend.core.llm import GroqClient
from backend.core.rag.documents import seed_knowledge
from backend.engine import memory
from backend.engine.classifier import LABELS, classification_history
from backend.engine.knowledge import KnowledgeBase
from backend.engine.orchestrator import Orchestrator, TurnResult

CASES_PATH = PROJECT_ROOT / "evals" / "data" / "classification_cases.json"
RESULTS_PATH = PROJECT_ROOT / "evals" / "results" / "classification_eval.json"
EVAL_DB_PATH = PROJECT_ROOT / "runtime" / "evals" / "classification_eval.db"
EVAL_TODAY = date(2026, 12, 13)     # fixed "today": COMP-001 v1 in force, results reproducible
MAX_USER_TURNS = 6                  # safety cap on one conversation
RETRY_WAITS_SECONDS = (30, 60)      # if the LLM is unavailable (rate limit), wait and resend the turn


def load_cases(split: str) -> list[dict[str, Any]]:
    cases = json.loads(CASES_PATH.read_text(encoding="utf-8"))["cases"]
    return [case for case in cases if split == "all" or case["split"] == split]


class SimulatedUser:
    """Answers each question from the case's scripted answers, by fact key."""

    def __init__(self, answers: dict[str, str]) -> None:
        self.answers = dict(answers)
        self.given: set[str] = set()

    def reply(self, questions: list[dict[str, str]]) -> str:
        parts = []
        for question in questions:
            key = question["fact_key"]
            if key in self.answers and key not in self.given:
                parts.append(self.answers[key])
                self.given.add(key)
        if not parts:   # asked about something we have no scripted answer for: volunteer the rest
            remaining = [key for key in self.answers if key not in self.given]
            parts = [self.answers[key] for key in remaining]
            self.given.update(remaining)
        return " ".join(parts) or "That's all I know."


def send(orchestrator: Orchestrator, session_id: int, user: auth.User, text: str) -> TurnResult:
    result = orchestrator.handle_message(session_id, user, text)
    for wait in RETRY_WAITS_SECONDS:
        if result.error is None:
            break
        print(f"    LLM unavailable ({result.error}); waiting {wait}s and resending")
        time.sleep(wait)
        result = orchestrator.handle_message(session_id, user, text)
    return result


def dropped_as_repeat(result: TurnResult) -> int:
    """How many questions the clarifier guard removed because the fact was already known or already asked."""
    return sum(1 for step in result.trace if step["step"] == "clarify"
               for _, reason in step.get("dropped", []) if reason in ("already_known", "already_asked"))


def run_case(orchestrator: Orchestrator, conn: sqlite3.Connection, user: auth.User, case: dict) -> dict[str, Any]:
    started = time.perf_counter()
    session_id = orchestrator.create_session(user, f"eval {case['id']}")
    simulated = SimulatedUser(case.get("answers", {}))
    question_turns = redundant = 0
    asked: list[str] = []
    results = [send(orchestrator, session_id, user, case["text"])]

    while len(results) < MAX_USER_TURNS and results[-1].questions and results[-1].error is None:
        question_turns += 1
        known = set(memory.get_facts(conn, session_id))
        for question in results[-1].questions:
            key = question["fact_key"]
            asked.append(key)
            if key in simulated.given or (key in known and key != "label_disambiguation"):
                redundant += 1
        results.append(send(orchestrator, session_id, user, simulated.reply(results[-1].questions)))
    result = results[-1]

    session = conn.execute("SELECT classification, fsm_state FROM sessions WHERE id = ?", (session_id,)).fetchone()
    history = classification_history(conn, session_id)
    last = history[-1]["evidence"] if history else {}
    llm = conn.execute(
        "SELECT COUNT(*) AS calls, COALESCE(SUM(tokens_in), 0) AS tin, COALESCE(SUM(tokens_out), 0) AS tout, "
        "COALESCE(SUM(latency_ms), 0) AS ms, SUM(payload_json LIKE '%\"from_cache\": true%') AS cached "
        "FROM audit_logs WHERE event_type = 'llm_call' AND session_id = ?", (session_id,)).fetchone()
    models = [row["model"] for row in conn.execute(
        "SELECT DISTINCT model FROM audit_logs WHERE event_type = 'llm_call' AND session_id = ?", (session_id,))]

    predicted = session["classification"] or "none"
    correct = predicted == case["expected"]
    if correct and case["expected"] == "duplicate":
        correct = last.get("duplicate_of") == case.get("duplicate_of")
    return {
        "id": case["id"], "split": case["split"], "expected": case["expected"], "predicted": predicted,
        "correct": correct, "duplicate_of": last.get("duplicate_of"), "flags": last.get("flags", []),
        "final_state": session["fsm_state"], "clarification_turns": question_turns, "questions_asked": asked,
        "redundant_questions": redundant, "guard_dropped_repeats": sum(map(dropped_as_repeat, results)),
        "llm_calls": llm["calls"], "cached_calls": llm["cached"] or 0,
        "tokens_in": llm["tin"], "tokens_out": llm["tout"], "llm_latency_ms": round(llm["ms"], 1),
        "wall_ms": round((time.perf_counter() - started) * 1000, 1), "models": models,
        "error": result.error,
    }


def summarise(rows: list[dict[str, Any]]) -> dict[str, Any]:
    n = len(rows)
    labels = list(LABELS)
    confusion = {exp: Counter(r["predicted"] for r in rows if r["expected"] == exp) for exp in labels}
    per_class = {}
    for label in labels:
        true_positive = sum(1 for r in rows if r["expected"] == label and r["correct"])
        predicted = sum(1 for r in rows if r["predicted"] == label)
        actual = sum(1 for r in rows if r["expected"] == label)
        per_class[label] = {
            "precision": round(true_positive / predicted, 3) if predicted else None,
            "recall": round(true_positive / actual, 3) if actual else None,
            "support": actual,
        }
    return {
        "cases": n,
        "accuracy": round(sum(r["correct"] for r in rows) / n, 3),
        "per_class": per_class,
        "confusion": {exp: dict(counts) for exp, counts in confusion.items()},
        "avg_clarification_turns": round(sum(r["clarification_turns"] for r in rows) / n, 2),
        "redundant_questions_total": sum(r["redundant_questions"] for r in rows),
        "guard_dropped_repeats_total": sum(r["guard_dropped_repeats"] for r in rows),
        "escalated": sum(r["final_state"] == "ESCALATED" for r in rows),
        "errors": sum(r["error"] is not None for r in rows),
        "avg_llm_calls": round(sum(r["llm_calls"] for r in rows) / n, 2),
        "avg_tokens_in": round(sum(r["tokens_in"] for r in rows) / n),
        "avg_tokens_out": round(sum(r["tokens_out"] for r in rows) / n),
        "avg_llm_latency_ms": round(sum(r["llm_latency_ms"] for r in rows) / n, 1),
        "avg_wall_ms": round(sum(r["wall_ms"] for r in rows) / n, 1),
        "cached_calls": sum(r["cached_calls"] for r in rows),
    }


def _fmt(value: float | None) -> str:
    return "-" if value is None else f"{value:.3f}"


def print_report(split: str, summary: dict[str, Any], rows: list[dict[str, Any]]) -> None:
    print(f"\nClassification eval on split '{split}': {summary['cases']} cases")
    print(f"accuracy {summary['accuracy']:.3f}   avg clarification turns {summary['avg_clarification_turns']}   "
          f"redundant questions {summary['redundant_questions_total']}   "
          f"repeats dropped by guard {summary['guard_dropped_repeats_total']}   "
          f"escalated {summary['escalated']}   errors {summary['errors']}")
    print(f"per case: {summary['avg_llm_calls']} LLM calls, {summary['avg_tokens_in']} tokens in / "
          f"{summary['avg_tokens_out']} out, LLM {summary['avg_llm_latency_ms']:.0f} ms, "
          f"wall {summary['avg_wall_ms']:.0f} ms ({summary['cached_calls']} cached calls)")
    print(f"\n{'label':<15}{'precision':>10}{'recall':>8}{'support':>9}")
    for label, m in summary["per_class"].items():
        print(f"{label:<15}{_fmt(m['precision']):>10}{_fmt(m['recall']):>8}{m['support']:>9}")
    columns = list(LABELS) + ["none"]
    print("\nconfusion (rows = expected, columns = predicted)")
    print(f"{'':<15}" + "".join(f"{c[:11]:>12}" for c in columns))
    for expected, counts in summary["confusion"].items():
        print(f"{expected:<15}" + "".join(f"{counts.get(c, 0):>12}" for c in columns))
    wrong = [r for r in rows if not r["correct"]]
    if wrong:
        print("\nmisclassified:")
        for r in wrong:
            print(f"  {r['id']}: expected {r['expected']}, got {r['predicted']} (state {r['final_state']}, "
                  f"flags {r['flags']}, duplicate_of {r['duplicate_of']})")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--split", choices=("dev", "test", "all"), default="test")
    parser.add_argument("--limit", type=int, default=None, help="only the first N cases")
    parser.add_argument("--pause", type=float, default=2.0, help="seconds between cases (rate limits)")
    args = parser.parse_args(argv)

    settings = Settings()
    if not settings.has_groq_key:
        print("GROQ_API_KEY is not set: this eval needs the real LLM (unit tests use FakeLLM).")
        return 1

    EVAL_DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = db.connect(EVAL_DB_PATH)
    db.init_db(conn)
    users = {u.username: u for u in auth.seed_demo_users(conn, settings)}
    seed_knowledge(conn, settings.knowledge_dir)
    knowledge = KnowledgeBase.from_settings(conn, settings)
    orchestrator = Orchestrator(conn, GroqClient(settings, conn=conn), knowledge, today=lambda: EVAL_TODAY)

    cases = load_cases(args.split)[: args.limit]
    rows = []
    for index, case in enumerate(cases, start=1):
        row = run_case(orchestrator, conn, users["ops_user"], case)
        rows.append(row)
        mark = "ok " if row["correct"] else "XX "
        print(f"[{index:>2}/{len(cases)}] {mark}{case['id']}: expected {row['expected']:<13} got "
              f"{row['predicted']:<13} turns {row['clarification_turns']}  {row['wall_ms'] / 1000:.1f}s")
        if index < len(cases) and row["cached_calls"] < row["llm_calls"]:
            time.sleep(args.pause)

    summary = summarise(rows)
    report = {"today": EVAL_TODAY.isoformat(), "model": settings.groq_model,
              "fallback_model": settings.groq_fallback_model, "summary": summary, "cases": rows}
    if args.limit is None:   # partial runs are never saved
        saved = json.loads(RESULTS_PATH.read_text(encoding="utf-8")) if RESULTS_PATH.exists() else {}
        saved[args.split] = report
        RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
        RESULTS_PATH.write_text(json.dumps(saved, indent=2) + "\n", encoding="utf-8")
        print(f"\nSaved to {RESULTS_PATH.relative_to(PROJECT_ROOT)}")
    print_report(args.split, summary, rows)
    conn.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
