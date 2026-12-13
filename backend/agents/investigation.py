"""The bounded ReAct investigation loop, and the checks on its report.

Each turn the LLM returns AgentDecision: a next_action (one tool call) or a conclusion (the report).
The loop stops at max_steps tool calls or max_tokens for the session; both raise LimitReached.
Every step is saved (journal.agent_steps) BEFORE the next LLM call, so a crash or an LLM outage
resumes from the last completed step.
"""

import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass

from backend.agents import journal
from backend.agents.models import AgentDecision, InvestigationReport
from backend.agents.prompts import load_prompt
from backend.agents.tools import LLM_INVESTIGATION_TOOLS, ToolContext, ToolRegistry
from backend.core.guardrails import Evidence, verify_answer
from backend.core.llm import LLMClient

STEP_OUTPUT_CHARS_IN_PROMPT = 1800
DOC_KEY = re.compile(r"\[doc:([^\]\s]+)\]")
DOC_ID = re.compile(r"\b([A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+@v\d+)\b")


class LimitReached(Exception):
    def __init__(self, kind: str, detail: str) -> None:
        super().__init__(f"{kind}: {detail}")
        self.kind = kind


@dataclass(frozen=True)
class Limits:
    max_steps: int = 12
    max_tokens: int = 150_000


def _steps_text(steps: list[journal.Step]) -> str:
    if not steps:
        return "(no steps yet)"
    blocks = []
    for s in steps:
        output = s.output if len(s.output) <= STEP_OUTPUT_CHARS_IN_PROMPT else s.output[:STEP_OUTPUT_CHARS_IN_PROMPT] + " ..."
        blocks.append(f"STEP {s.step}: {s.tool}({json.dumps(s.args, default=str)}) -> {'ok' if s.ok else 'FAILED'}\n"
                      f"thought: {s.thought}\noutput:\n{output}")
    return "\n\n".join(blocks)


def run_investigation(
    llm: LLMClient, conn: sqlite3.Connection, registry: ToolRegistry, ctx: ToolContext, briefing: str,
    round_number: int, limits: Limits, progress: Callable[[str], None],
) -> tuple[InvestigationReport, list[journal.Step]]:
    steps = journal.load_steps(conn, ctx.session_id, round_number)
    system = load_prompt("investigator", tools=registry.catalog("INVESTIGATING", only=LLM_INVESTIGATION_TOOLS),
                         as_of=ctx.as_of.isoformat(), max_steps=str(limits.max_steps))
    while True:
        if len(steps) >= limits.max_steps:
            raise LimitReached("max_steps", f"{len(steps)} tool calls used without a conclusion")
        used = journal.session_tokens(conn, ctx.session_id)
        if used >= limits.max_tokens:
            raise LimitReached("max_tokens", f"{used} tokens used (limit {limits.max_tokens})")

        # wording: "actions", not "tools" -- gpt-oss otherwise emits native tool calls (DECISION_LOG D-036)
        user = (f"{briefing}\n\nSTEPS SO FAR ({len(steps)} of {limits.max_steps} actions used):\n"
                f"{_steps_text(steps)}\n\nDecide the next step or conclude. Reply with the JSON object only.")
        decision: AgentDecision = llm.chat([{"role": "system", "content": system}, {"role": "user", "content": user}],
                                           schema=AgentDecision, session_id=ctx.session_id).parsed
        if decision.conclusion is not None:
            progress(f"conclusion: {decision.conclusion.recommended_action} "
                     f"(confidence {decision.conclusion.confidence})")
            return decision.conclusion, steps

        action = decision.next_action
        assert action is not None
        if action.tool in LLM_INVESTIGATION_TOOLS:
            call = registry.call(ctx, "INVESTIGATING", action.tool, action.args)
            ok, output = call.ok, call.as_text()
        else:   # e.g. propose_config_change: the agent's CODE does that after a verified conclusion
            ok, output = False, (f"ERROR: tool '{action.tool}' is not available during investigation; "
                                 f"available: {sorted(LLM_INVESTIGATION_TOOLS)}")
        step = journal.Step(len(steps) + 1, decision.thought_summary, action.tool, action.args, ok, output)
        journal.record_step(conn, ctx.session_id, round_number, step)
        steps.append(step)
        progress(f"step {step.step}: {step.tool} {json.dumps(step.args, default=str)[:120]} -> "
                 f"{'ok' if ok else 'FAILED'}: {output.splitlines()[0][:100] if output else ''}")


# ------------------------------------------------------------------ verification of the report
def _normalise(text: str) -> str:
    return " ".join(text.lower().split())


def seen_doc_ids(steps: list[journal.Step]) -> list[str]:
    """Document keys and versioned ids that appeared in tool outputs (what the report may cite)."""
    found: set[str] = set()
    for s in steps:
        found.update(DOC_KEY.findall(s.output))
        found.update(DOC_ID.findall(s.output))
    return sorted(found)


def check_report(report: InvestigationReport, steps: list[journal.Step]) -> list[str]:
    """Everything wrong with the report's grounding; [] means it passed."""
    problems: list[str] = []
    outputs = {s.step: s.output for s in steps}
    if not report.evidence:
        problems.append("the report cites no evidence")
    for item in report.evidence:
        if item.step not in outputs:
            problems.append(f"evidence cites step {item.step}, which does not exist")
        elif _normalise(item.quote) not in _normalise(outputs[item.step]):
            problems.append(f"quote not found in step {item.step}: {item.quote!r}")
    if report.is_intentional_policy and not report.policy_refs:
        problems.append("is_intentional_policy is true but no policy_refs are given")

    text = " ".join([report.expected_vs_actual, report.root_cause, report.user_message,
                     *(f"[doc:{ref}]" for ref in report.policy_refs)])
    verification = verify_answer(text, Evidence(tool_outputs=[s.output for s in steps],
                                                retrieved_doc_ids=seen_doc_ids(steps)))
    problems += [f"number not found in any tool output: {n}" for n in verification.unsupported_numbers]
    problems += [f"citation of a document no tool returned: {d}" for d in verification.bad_citations]
    return problems


def repair_report(
    llm: LLMClient, ctx: ToolContext, briefing: str, steps: list[journal.Step], report: InvestigationReport,
    problems: list[str],
) -> InvestigationReport:
    """ONE repair attempt: show the LLM exactly what failed verification."""
    user = (f"{briefing}\n\nSTEPS:\n{_steps_text(steps)}\n\nYOUR REPORT:\n{report.model_dump_json()}\n\n"
            "The report failed verification:\n- " + "\n- ".join(problems) +
            "\nReturn a corrected report (the conclusion object only). Quote tool outputs exactly, use numbers "
            "exactly as they appear in the outputs, and cite only documents that a tool returned.")
    system = "You correct an investigation report so every quote, number and citation is grounded."
    return llm.chat([{"role": "system", "content": system}, {"role": "user", "content": user}],
                    schema=InvestigationReport, session_id=ctx.session_id).parsed
