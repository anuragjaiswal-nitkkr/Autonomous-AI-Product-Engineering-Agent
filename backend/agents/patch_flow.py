"""Patch attempts with recovery, and the failure analysis used when every attempt failed.

Attempt N:  revert workspace to baseline -> LLM proposes edits + a NEW regression test ->
            apply_patch_isolated -> run_sandbox_tests (full suite) -> record the attempt.
Attempt 2+ is shown the earlier diffs and failing output and must say which assumption was wrong.
"""

import json
import sqlite3
from collections.abc import Callable
from typing import Any

from backend.agents import journal
from backend.agents.models import FailureAnalysis, PatchProposal
from backend.agents.prompts import load_prompt
from backend.agents.tools import ToolContext, ToolRegistry
from backend.agents.workspace import diff_vs_baseline, resolve_path, revert_to_baseline
from backend.core import audit
from backend.core.llm import LLMClient

FILE_CHARS_IN_PROMPT = 8000
NOT_STATED = "(the agent did not state which assumption was wrong)"


def _files_for_prompt(ctx: ToolContext, steps: list[journal.Step]) -> str:
    """Current (baseline) content of every app file the investigation read, WITHOUT line numbers."""
    names: list[str] = []
    for s in steps:
        if s.tool == "read_code" and s.ok and s.args.get("path") and s.args["path"] not in names:
            names.append(str(s.args["path"]))
    blocks = []
    for name in names:
        try:
            path = resolve_path(ctx.workspace, name)
            content = path.read_text(encoding="utf-8")
        except Exception:  # noqa: BLE001 - a bad path from the investigation is simply skipped
            continue
        blocks.append(f"=== {name} ===\n{content[:FILE_CHARS_IN_PROMPT]}")
    tests = "\n".join(f"- {name}" for name in sorted(ctx.workspace.protected))
    return "\n\n".join(blocks) + f"\n\nPROTECTED EXISTING TEST FILES (never edit):\n{tests}"


def _attempts_text(attempts: list[journal.Attempt]) -> str:
    return "\n\n".join(
        f"ATTEMPT {a.attempt}: hypothesis: {a.hypothesis}\nwrong assumption stated: {a.wrong_assumption}\n"
        f"result: {a.test_summary}\ndiff:\n{a.diff[:3000]}\nfailing output (end):\n{a.test_output[-2500:]}"
        for a in attempts)


def run_patch_attempts(
    llm: LLMClient, conn: sqlite3.Connection, registry: ToolRegistry, ctx: ToolContext,
    report: dict[str, Any], steps: list[journal.Step], round_number: int, max_attempts: int,
    reviewer_feedback: str | None, progress: Callable[[str], None],
) -> tuple[bool, list[journal.Attempt]]:
    attempts = journal.load_attempts(conn, ctx.session_id, round_number)
    files = _files_for_prompt(ctx, steps)
    while len(attempts) < max_attempts:
        number = len(attempts) + 1
        revert_to_baseline(ctx.workspace)          # every attempt starts from the untouched copy
        ctx.last_test_run = None
        user = (f"INVESTIGATION REPORT:\n{json.dumps(report, indent=1)[:5000]}\n\nCURRENT FILES:\n{files}\n\n"
                + (f"REVIEWER FEEDBACK ON THE PREVIOUS PULL REQUEST:\n{reviewer_feedback}\n\n" if reviewer_feedback else "")
                + (f"PREVIOUS ATTEMPTS (all failed):\n{_attempts_text(attempts)}\n\n" if attempts else "")
                + f"This is attempt {number} of {max_attempts}.")
        proposal: PatchProposal = llm.chat(
            [{"role": "system", "content": load_prompt("patcher")}, {"role": "user", "content": user}],
            schema=PatchProposal, session_id=ctx.session_id).parsed
        wrong = proposal.wrong_assumption
        if number > 1 and not (wrong or "").strip():
            audit.log_event(conn, "missing_wrong_assumption", actor=ctx.actor, session_id=ctx.session_id,
                            payload={"attempt": number})
            wrong = NOT_STATED

        edits = [edit.model_dump() for edit in proposal.edits]
        if proposal.regression_test is not None:
            edits.append({"file": proposal.regression_test.path, "old_text": "",
                          "new_text": proposal.regression_test.content})
        applied = registry.call(ctx, "PATCH_TESTING", "apply_patch_isolated",
                                {"edits": edits, "message": f"attempt {number}: {proposal.hypothesis}"[:200]})
        progress(f"attempt {number}: {proposal.hypothesis[:120]} -> patch {'applied' if applied.ok else 'REJECTED'}")
        if applied.ok:
            registry.call(ctx, "PATCH_TESTING", "run_sandbox_tests", {})
        run = ctx.last_test_run
        passed = applied.ok and run is not None and run.ok
        summary = run.summary if run else f"patch not applied: {applied.error}"
        attempt = journal.Attempt(number, proposal.hypothesis, wrong, diff_vs_baseline(ctx.workspace), passed,
                                  summary, (run.output if run else applied.error or "")[-6000:])
        journal.record_attempt(conn, ctx.session_id, round_number, attempt)
        attempts.append(attempt)
        progress(f"attempt {number}: {summary}")
        if passed:
            return True, attempts
    return False, attempts


def analyse_failure(
    llm: LLMClient, ctx: ToolContext, report: dict[str, Any], attempts: list[journal.Attempt],
) -> FailureAnalysis:
    user = (f"INVESTIGATION REPORT:\n{json.dumps(report, indent=1)[:4000]}\n\n"
            f"ATTEMPTS:\n{_attempts_text(attempts)}")
    return llm.chat([{"role": "system", "content": load_prompt("failure_analysis")}, {"role": "user", "content": user}],
                    schema=FailureAnalysis, session_id=ctx.session_id).parsed


def try_partial_fix(registry: ToolRegistry, ctx: ToolContext, analysis: FailureAnalysis,
                    progress: Callable[[str], None]) -> dict[str, Any] | None:
    """Apply only the 'safe partial' edits on a clean copy; keep them (committed) only if the suite passes."""
    if not analysis.safe_partial_edits:
        return None
    revert_to_baseline(ctx.workspace)
    ctx.last_test_run = None
    applied = registry.call(ctx, "PATCH_TESTING", "apply_patch_isolated",
                            {"edits": [e.model_dump() for e in analysis.safe_partial_edits],
                             "message": "safe partial fix (needs human review)"})
    if applied.ok:
        registry.call(ctx, "PATCH_TESTING", "run_sandbox_tests", {})
    run = ctx.last_test_run
    if not (applied.ok and run is not None and run.ok):
        progress(f"partial fix: not safe ({run.summary if run else applied.error})")
        revert_to_baseline(ctx.workspace)
        return None
    progress(f"partial fix: {run.summary}")
    return {"diff": diff_vs_baseline(ctx.workspace), "tests": run.summary}
