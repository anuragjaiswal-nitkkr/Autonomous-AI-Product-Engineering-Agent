"""The bug agent: investigate -> verify the report -> act (patch / config change / explain / escalate).

It plugs into the FSM for sessions classified `bug` or `config_or_ops`:

  INVESTIGATING --(report: patch)----------> PATCH_TESTING --(green suite + PR)--> AWAITING_APPROVAL
               --(report: config_change)--> AWAITING_APPROVAL (admin decides; never applied)
               --(report: no_change)------> CLOSED (working as intended, with the policy cited)
               --(limits / low confidence / unknown cause)----------------------> ESCALATED
  PATCH_TESTING --(all attempts fail)-----> ESCALATED (escalation report: diffs, failures, analysis)

The code, not the LLM, enforces the safety rules: which tools exist in each state (FSM), protected
tests, a read-only database, no PR without a green suite, never patching an intentional policy,
and never changing the calling window.

run() is safe to call again at any time: every step, attempt and report is in SQLite, so after an
LLM outage it resumes where it stopped. The session's state and workspace are always kept.
"""

import json
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from backend.agents import journal
from backend.agents.investigation import LimitReached, Limits, check_report, repair_report, run_investigation
from backend.agents.models import InvestigationReport
from backend.agents.patch_flow import analyse_failure, run_patch_attempts, try_partial_fix
from backend.agents.tools import ToolContext, ToolRegistry, build_registry
from backend.agents.workspace import WorkspaceError, get_or_create_workspace, revert_to_baseline
from backend.core import audit
from backend.core.config import Settings
from backend.core.faults import FaultInjector
from backend.core.llm import LLMClient, LLMError
from backend.engine import fsm, memory
from backend.engine.classifier import CONFIDENCE_THRESHOLD, PENALTY, Classification, save_classification

ACTOR = "bug_agent"
PAUSED = ("The investigation is paused because {reason}. Nothing was lost: the steps so far and the "
          "workspace are saved, and the request stays in state {state}. It can be resumed.")


@dataclass
class AgentResult:
    fsm_state: str
    message: str
    report: dict[str, Any] | None = None
    paused: bool = False
    approval_id: int | None = None
    notes: list[str] = field(default_factory=list)


# ------------------------------------------------------------------ small DB helpers
def session_as_of(conn: sqlite3.Connection, session_id: int, today: Callable[[], date]) -> date:
    row = conn.execute("SELECT as_of FROM sessions WHERE id = ?", (session_id,)).fetchone()
    return date.fromisoformat(row["as_of"]) if row and row["as_of"] else today()


def set_session_as_of(conn: sqlite3.Connection, session_id: int, as_of: date | None, actor: str) -> None:
    """Judge this session as if today were `as_of` (None = the real today). Audited."""
    conn.execute("UPDATE sessions SET as_of = ? WHERE id = ?", (as_of.isoformat() if as_of else None, session_id))
    audit.log_event(conn, "session_as_of_set", actor=actor, session_id=session_id,
                    payload={"as_of": as_of.isoformat() if as_of else None})


def requester_role(conn: sqlite3.Connection, session_id: int) -> str:
    row = conn.execute("SELECT u.role FROM sessions s JOIN users u ON u.id = s.user_id WHERE s.id = ?",
                       (session_id,)).fetchone()
    return row["role"] if row else "ops_user"


def notify(conn: sqlite3.Connection, session_id: int, roles: list[str], message: str) -> None:
    for role in dict.fromkeys(roles):          # de-duplicated, order kept
        conn.execute("INSERT INTO notifications (user_role, session_id, message) VALUES (?, ?, ?)",
                     (role, session_id, message))
    audit.log_event(conn, "notified", actor=ACTOR, session_id=session_id,
                    payload={"roles": list(dict.fromkeys(roles)), "message": message[:200]})


def open_ticket(conn: sqlite3.Connection, session_id: int, ticket_type: str, title: str,
                assignee_role: str, actor: str, note: str) -> int:
    cursor = conn.execute("INSERT INTO tickets (session_id, type, title, assignee_role) VALUES (?, ?, ?, ?)",
                          (session_id, ticket_type, title[:200], assignee_role))
    ticket_id = int(cursor.lastrowid)
    conn.execute("INSERT INTO ticket_events (ticket_id, from_status, to_status, actor, note) "
                 "VALUES (?, NULL, 'open', ?, ?)", (ticket_id, actor, note))
    audit.log_event(conn, "ticket_opened", actor=actor, session_id=session_id,
                    payload={"ticket_id": ticket_id, "type": ticket_type, "assignee_role": assignee_role})
    return ticket_id


# ------------------------------------------------------------------ the agent
class BugAgent:
    def __init__(
        self, conn: sqlite3.Connection, llm: LLMClient, knowledge: Any, settings: Settings,
        today: Callable[[], date], faults: FaultInjector | None = None,
        progress: Callable[[str], None] | None = None, registry: ToolRegistry | None = None,
    ) -> None:
        self.conn = conn
        self.llm = llm
        self.knowledge = knowledge
        self.settings = settings
        self.today = today
        self.faults = faults if faults is not None else FaultInjector()
        self.progress = progress or (lambda _message: None)
        self.registry = registry or build_registry()
        self.limits = Limits(settings.agent_max_steps, settings.agent_max_tokens_per_session)

    def run(self, session_id: int) -> AgentResult:
        """Do whatever the session's current state needs. Never loses the state or the workspace."""
        state = fsm.current_state(self.conn, session_id)
        try:
            if state == "INVESTIGATING":
                return self._investigate_and_act(session_id)
            if state == "PATCH_TESTING":
                return self._patch(session_id, self._context(session_id))
        except (LLMError, WorkspaceError) as error:
            state = fsm.current_state(self.conn, session_id)
            audit.log_event(self.conn, "agent_paused", actor=ACTOR, session_id=session_id,
                            payload={"error_type": type(error).__name__, "error": str(error)[:300],
                                     "state_kept": state})
            reason = ("the AI model is unavailable right now" if isinstance(error, LLMError)
                      else "the isolated workspace could not be prepared")
            self.progress(f"paused: {type(error).__name__}: {str(error)[:120]}")
            return AgentResult(state, PAUSED.format(reason=reason, state=state), paused=True)
        return AgentResult(state, f"Nothing for the bug agent to do in state {state}.")

    # ------------------------------------------------------------------ helpers
    def _context(self, session_id: int) -> ToolContext:
        workspace = get_or_create_workspace(self.conn, session_id, self.settings.workspaces_dir)
        return ToolContext(
            conn=self.conn, session_id=session_id, workspace=workspace,
            as_of=session_as_of(self.conn, session_id, self.today), knowledge=self.knowledge,
            faults=self.faults, max_output_chars=self.settings.agent_tool_output_chars,
            test_timeout=self.settings.sandbox_test_timeout_seconds,
            github_pr_enabled=self.settings.github_pr_enabled)

    def _move(self, session_id: int, to_state: str, reason: str) -> None:
        fsm.transition(self.conn, session_id, to_state, ACTOR, reason)
        self.progress(f"state -> {to_state} ({reason[:100]})")

    def _briefing(self, session_id: int, as_of: date) -> str:
        session = self.conn.execute("SELECT classification FROM sessions WHERE id = ?", (session_id,)).fetchone()
        messages = memory.get_messages(self.conn, session_id)
        request = next((m["content"] for m in messages if m["role"] == "user"), "")
        facts = memory.facts_as_text(memory.get_facts(self.conn, session_id))
        feedback = self._reviewer_feedback(session_id)
        text = (f"REQUEST: {request}\nCLASSIFIED AS: {session['classification']}\nTODAY (as_of): {as_of.isoformat()}\n"
                f"KNOWN FACTS:\n{facts}")
        if feedback:
            text += (f"\n\nA HUMAN REVIEWER REJECTED THE PREVIOUS FIX. Their comment is new evidence; "
                     f"take it into account:\n{feedback}")
        return text

    def _reviewer_feedback(self, session_id: int) -> str | None:
        fact = memory.get_facts(self.conn, session_id).get("reviewer_feedback")
        return fact.value if fact else None

    # ------------------------------------------------------------------ INVESTIGATING
    def _investigate_and_act(self, session_id: int) -> AgentResult:
        ctx = self._context(session_id)
        round_number = journal.review_round(self.conn, session_id)
        if round_number > 0 and not journal.load_steps(self.conn, session_id, round_number):
            revert_to_baseline(ctx.workspace)     # a new round starts from the untouched copy
        briefing = self._briefing(session_id, ctx.as_of)
        self.progress(f"investigating session {session_id} (round {round_number}, as_of {ctx.as_of})")
        try:
            report, steps = run_investigation(self.llm, self.conn, self.registry, ctx, briefing, round_number,
                                              self.limits, self.progress)
        except LimitReached as limit:
            return self._limit_reached(session_id, round_number, limit)

        report_dict = self._verify(ctx, briefing, steps, report)
        return self._act(session_id, ctx, report_dict, steps, round_number)

    def _limit_reached(self, session_id: int, round_number: int, limit: LimitReached) -> AgentResult:
        steps = journal.load_steps(self.conn, session_id, round_number)
        audit.log_event(self.conn, "agent_limit_reached", actor=ACTOR, session_id=session_id,
                        payload={"limit": limit.kind, "detail": str(limit), "steps": len(steps),
                                 "tokens": journal.session_tokens(self.conn, session_id)})
        partial = {"reason": f"limit reached: {limit}", "steps_so_far": [
            {"step": s.step, "tool": s.tool, "args": s.args, "ok": s.ok, "thought": s.thought,
             "output_start": s.output[:300]} for s in steps]}
        journal.save_report(self.conn, session_id, "escalation", partial)
        return self._escalate(session_id, f"investigation limit reached ({limit.kind})", partial,
                              owners=["engineer"])

    def _verify(self, ctx: ToolContext, briefing: str, steps: list[journal.Step],
                report: InvestigationReport) -> dict[str, Any]:
        """The Stage 2 verifier on the report: one repair attempt, else lower confidence and flag it."""
        problems = check_report(report, steps)
        repaired = False
        if problems:
            self.progress(f"report failed verification ({len(problems)} problem(s)); asking for one repair")
            report = repair_report(self.llm, ctx, briefing, steps, report, problems)
            problems = check_report(report, steps)
            repaired = True
        flags: list[str] = []
        confidence = report.confidence
        if problems:
            flags.append("unverified_report")
            confidence = round(confidence * PENALTY, 3)
        result = {**report.model_dump(), "confidence": confidence, "flags": flags,
                  "verification_problems": problems, "repaired": repaired, "as_of": ctx.as_of.isoformat()}
        journal.save_report(self.conn, ctx.session_id, "investigation", result)
        audit.log_event(self.conn, "report_verified", actor=ACTOR, session_id=ctx.session_id,
                        payload={"passed": not problems, "repaired": repaired, "problems": problems[:5],
                                 "confidence": confidence, "action": report.recommended_action})
        self.progress(f"report: {report.recommended_action}, confidence {confidence}, "
                      f"verified={'yes' if not problems else 'NO'}; root cause: {report.root_cause[:150]}")
        return result

    def _act(self, session_id: int, ctx: ToolContext, report: dict[str, Any], steps: list[journal.Step],
             round_number: int) -> AgentResult:
        action = report["recommended_action"]
        if report["confidence"] < CONFIDENCE_THRESHOLD and action != "escalate":
            return self._escalate(session_id, f"confidence {report['confidence']} is below {CONFIDENCE_THRESHOLD}",
                                  report, owners=["engineer"])
        if report["is_intentional_policy"] and action == "patch":
            # code guard: behaviour that a policy requires is never "fixed" in code
            audit.log_event(self.conn, "patch_blocked_policy", actor=ACTOR, session_id=session_id,
                            payload={"policy_refs": report["policy_refs"]})
            return self._escalate(session_id, "the report says the behaviour is required by policy but "
                                  "recommends a code patch", report, owners=["engineer", "admin"])

        notes: list[str] = []
        if action in ("config_change", "no_change_explain") or report["is_intentional_policy"]:
            notes += self._reclassify_if_needed(session_id, report)

        if action == "patch":
            self._move(session_id, "PATCH_TESTING", "investigation found a code defect")
            result = self._patch(session_id, ctx, report, steps, round_number)
        elif action == "config_change":
            result = self._config_change(session_id, ctx, report)
        elif action == "no_change_explain":
            result = self._close_as_intended(session_id, report)
        else:
            result = self._escalate(session_id, "the investigation could not determine a safe fix", report,
                                    owners=["engineer"])
        result.notes = notes + result.notes
        return result

    def _reclassify_if_needed(self, session_id: int, report: dict[str, Any]) -> list[str]:
        """bug -> config_or_ops when the evidence shows the behaviour is configured/intended.

        Deterministic (no extra LLM call): the verified report IS the new evidence. The old label is kept
        in classification_history, and the FSM records INVESTIGATING -> CLASSIFIED -> INVESTIGATING.
        """
        current = self.conn.execute("SELECT classification FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if current["classification"] == "config_or_ops":
            return []
        quotes = [f"step {e['step']}: {e['quote']}" for e in report["evidence"]]
        new_evidence = report["root_cause"] + (f" Policy: {', '.join(report['policy_refs'])}."
                                               if report["policy_refs"] else "")
        classification = Classification(
            label="config_or_ops", confidence=report["confidence"],
            rationale=f"Investigation evidence: {report['root_cause']}", evidence=quotes, duplicate_of=None,
            alternative_label=current["classification"], separating_question=None, flags=["from_investigation"])
        save_classification(self.conn, session_id, classification, ACTOR, "investigation evidence",
                            previous_label=current["classification"] or "none", new_evidence=new_evidence)
        self._move(session_id, "CLASSIFIED", f"reclassified {current['classification']} -> config_or_ops")
        target, _handler = fsm.route_for("config_or_ops")
        self._move(session_id, target, "route config_or_ops -> bug_agent")
        return [f"reclassified from {current['classification']} to config_or_ops"]

    def _config_change(self, session_id: int, ctx: ToolContext, report: dict[str, Any]) -> AgentResult:
        spec = report.get("config_change")
        if not spec:   # a config/ops problem that is not one config key: hand it to ops as a ticket
            ticket = open_ticket(self.conn, session_id, "config_or_ops", report["root_cause"][:120], "admin",
                                 ACTOR, "ops issue found by investigation")
            self._move(session_id, "TICKET_OPEN", f"ops ticket #{ticket}")
            notify(self.conn, session_id, ["admin", requester_role(self.conn, session_id)],
                   f"Ops ticket #{ticket}: {report['root_cause'][:150]}")
            return AgentResult("TICKET_OPEN", f"{report['user_message']}\n\nI opened ops ticket #{ticket}.", report)

        call = self.registry.call(ctx, "INVESTIGATING", "propose_config_change", {
            "name": spec["section"], "key": spec["key"], "new_value": spec["new_value"],
            "justification": spec["justification"], "policy_refs": report["policy_refs"]})
        self.progress(f"propose_config_change -> {'ok' if call.ok else 'REFUSED'}: {call.as_text()[:150]}")
        if not call.ok:
            return self._escalate(session_id, f"the proposed config change was refused: {call.error}", report,
                                  owners=["admin", "engineer"])
        approval_id = self._latest_approval(session_id, "config_change")
        self._move(session_id, "AWAITING_APPROVAL", f"config change #{approval_id} awaits admin approval")
        notify(self.conn, session_id, ["admin"],
               f"Config change #{approval_id} needs your approval: {spec['section']}.{spec['key']} -> "
               f"{json.dumps(spec['new_value'])} ({', '.join(report['policy_refs'])}).")
        notify(self.conn, session_id, [requester_role(self.conn, session_id)],
               "A configuration change was proposed for your request and is waiting for admin approval.")
        message = (f"{report['user_message']}\n\nI proposed changing {spec['section']}.{spec['key']} to "
                   f"{json.dumps(spec['new_value'])}. It is NOT applied: an admin must approve it "
                   f"(approval #{approval_id}).")
        return AgentResult("AWAITING_APPROVAL", message, report, approval_id=approval_id)

    def _close_as_intended(self, session_id: int, report: dict[str, Any]) -> AgentResult:
        refs = ", ".join(f"[doc:{ref}]" for ref in report["policy_refs"])
        reason = f"working as intended ({', '.join(report['policy_refs']) or 'no policy cited'}, as of {report['as_of']})"
        self._move(session_id, "CLOSED", reason)
        message = report["user_message"] + (f"\n\nPolicy: {refs}" if refs else "")
        notify(self.conn, session_id, [requester_role(self.conn, session_id)],
               f"Closed as working as intended: {report['user_message'][:200]}")
        return AgentResult("CLOSED", message, report)

    def _escalate(self, session_id: int, reason: str, report: dict[str, Any],
                  owners: list[str]) -> AgentResult:
        self._move(session_id, "ESCALATED", reason)
        notify(self.conn, session_id, owners, f"Escalated: {reason}")
        message = (f"I could not resolve this safely on my own, so I escalated it to "
                   f"{' and '.join(owners)}: {reason}.")
        return AgentResult("ESCALATED", message, report)

    def _latest_approval(self, session_id: int, kind: str) -> int:
        row = self.conn.execute("SELECT id FROM approvals WHERE session_id = ? AND kind = ? ORDER BY id DESC LIMIT 1",
                                (session_id, kind)).fetchone()
        return int(row["id"])

    # ------------------------------------------------------------------ PATCH_TESTING
    def _patch(self, session_id: int, ctx: ToolContext, report: dict[str, Any] | None = None,
               steps: list[journal.Step] | None = None, round_number: int | None = None) -> AgentResult:
        round_number = journal.review_round(self.conn, session_id) if round_number is None else round_number
        report = report or journal.latest_report(self.conn, session_id, "investigation") or {}
        steps = steps if steps is not None else journal.load_steps(self.conn, session_id, round_number)
        # after a rejected PR there is exactly one more try
        max_attempts = self.settings.agent_max_patch_attempts if round_number == 0 else 1
        passed, attempts = run_patch_attempts(self.llm, self.conn, self.registry, ctx, report, steps,
                                              round_number, max_attempts, self._reviewer_feedback(session_id),
                                              self.progress)
        if passed:
            return self._open_pull_request(session_id, ctx, report, attempts)
        return self._escalate_failed_patch(session_id, ctx, report, attempts)

    def _open_pull_request(self, session_id: int, ctx: ToolContext, report: dict[str, Any],
                           attempts: list[journal.Attempt]) -> AgentResult:
        last = attempts[-1]
        ctx.report_json = json.dumps(report, default=str)
        body = (f"Root cause: {report.get('root_cause', '')}\n\nFix: {last.hypothesis}\n\n"
                f"Tests: {last.test_summary} (full sandbox suite, plus a new regression test)\n"
                f"Attempts: {len(attempts)}")
        call = self.registry.call(ctx, "PATCH_TESTING", "create_pull_request",
                                  {"title": f"fix: {last.hypothesis}"[:120], "body": body})
        if not call.ok:
            return self._escalate(session_id, f"the pull request was refused: {call.error}", report,
                                  owners=["engineer"])
        approval_id = self._latest_approval(session_id, "pr")
        self._move(session_id, "AWAITING_APPROVAL", f"pull request #{approval_id} awaits engineer review")
        notify(self.conn, session_id, ["engineer"],
               f"Pull request #{approval_id} is ready for review: {last.hypothesis[:150]}")
        notify(self.conn, session_id, [requester_role(self.conn, session_id)],
               "A fix for your request was tested and is waiting for engineer review.")
        message = (f"{report.get('user_message', '')}\n\nI fixed it on an isolated copy and the full test suite "
                   f"passes ({last.test_summary}). Pull request #{approval_id} is waiting for an engineer's review; "
                   "nothing is deployed automatically.")
        return AgentResult("AWAITING_APPROVAL", message, report, approval_id=approval_id)

    def _escalate_failed_patch(self, session_id: int, ctx: ToolContext, report: dict[str, Any],
                               attempts: list[journal.Attempt]) -> AgentResult:
        analysis = analyse_failure(self.llm, ctx, report, attempts)
        self.progress(f"failure analysis: {analysis.conflict_type}: {analysis.analysis[:150]}")
        partial = try_partial_fix(self.registry, ctx, analysis, self.progress)
        owners = analysis.suggested_owners or ["engineer", "pm_stakeholder"]
        escalation = {
            "reason": f"{len(attempts)} patch attempt(s) failed the test suite",
            "attempts": [{"attempt": a.attempt, "hypothesis": a.hypothesis, "wrong_assumption": a.wrong_assumption,
                          "diff": a.diff, "test_summary": a.test_summary,
                          "failing_tests": [line for line in a.test_output.splitlines() if line.startswith(("FAILED", "ERROR"))],
                          "test_output": a.test_output[-3000:]} for a in attempts],
            "analysis": analysis.analysis, "conflict_type": analysis.conflict_type,
            "suggested_owners": owners, "safe_partial_fix": partial,
            "investigation_root_cause": report.get("root_cause"),
        }
        journal.save_report(self.conn, session_id, "escalation", escalation)
        audit.log_event(self.conn, "patch_escalated", actor=ACTOR, session_id=session_id,
                        payload={"attempts": len(attempts), "conflict_type": analysis.conflict_type,
                                 "partial_fix": partial is not None})
        first_sentence = analysis.analysis.split(". ")[0].rstrip(".")[:300]
        result = self._escalate(session_id, f"{analysis.conflict_type.replace('_', ' ')}: {first_sentence}",
                                escalation, owners=["engineer", "pm_stakeholder"])
        if partial:
            result.message += (" A smaller change that keeps every test green was found and is attached to the "
                               "escalation report for a human to review.")
        return result
