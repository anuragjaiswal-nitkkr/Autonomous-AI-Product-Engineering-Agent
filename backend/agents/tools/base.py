"""The tool registry: the ONE path through which the bug agent touches anything.

registry.call(ctx, state, name, args) always, in this order:
  1. unknown tool?                       -> error result
  2. FSM: fsm.is_tool_allowed(state)?     -> refused + audited "tool_denied"
  3. Pydantic validation of the args      -> error result
  4. fault injection ("tool_error")       -> error result (tests the recovery path)
  5. run the tool; a safety refusal (ToolRejected) is audited under its own event type,
     e.g. "attempted_test_tampering", "sql_rejected", "path_outside_workspace"
  6. cut the output to max_output_chars (every character costs tokens)
  7. audit "tool_call": args, duration, success, output size
The tool functions never raise to the agent: the agent always gets a ToolCall it can read.
"""

import json
import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any

from pydantic import BaseModel, ValidationError

from backend.agents.workspace import PathOutsideWorkspace, Workspace
from backend.core import audit
from backend.core.faults import FaultInjector
from backend.engine import fsm


class ToolRejected(Exception):
    """A safety rule refused the call. `event` is the audit event type to record."""

    def __init__(self, event: str, message: str) -> None:
        super().__init__(message)
        self.event = event


@dataclass(frozen=True)
class SuiteRun:
    passed: int
    failed: int
    errors: int
    ok: bool
    commit: str        # the commit the suite ran on (a PR is only allowed for a green run on HEAD)
    summary: str
    output: str


@dataclass
class ToolContext:
    conn: sqlite3.Connection
    session_id: int
    workspace: Workspace
    as_of: date
    knowledge: Any = None                     # backend.engine.knowledge.KnowledgeBase (None in some tests)
    faults: FaultInjector = field(default_factory=FaultInjector)
    actor: str = "bug_agent"
    max_output_chars: int = 3000
    test_timeout: float = 180
    github_pr_enabled: bool = False
    last_test_run: SuiteRun | None = None
    report_json: str | None = None            # the investigation report, attached to a PR


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]
    run: Callable[[ToolContext, Any], str]


@dataclass(frozen=True)
class ToolCall:
    tool: str
    args: dict[str, Any]
    ok: bool
    output: str           # what the LLM sees (cut to max_output_chars)
    error: str | None
    duration_ms: float
    truncated: bool = False

    def as_text(self) -> str:
        return self.output if self.ok else f"ERROR: {self.error}"


def truncate(text: str, limit: int) -> tuple[str, bool]:
    if len(text) <= limit:
        return text, False
    return text[:limit] + f"\n... [output cut: {len(text) - limit} more characters]", True


class ToolRegistry:
    def __init__(self, tools: list[Tool]) -> None:
        self.tools = {tool.name: tool for tool in tools}

    def catalog(self, state: str, only: set[str] | None = None) -> str:
        """Tool descriptions + argument schemas for the prompt: only tools allowed in `state`."""
        lines = []
        for name, tool in sorted(self.tools.items()):
            if not fsm.is_tool_allowed(state, name) or (only is not None and name not in only):
                continue
            schema = tool.args_model.model_json_schema()
            args = {key: {k: v for k, v in spec.items() if k in ("type", "description", "default", "enum")}
                    for key, spec in schema.get("properties", {}).items()}
            lines.append(f"- {name}: {tool.description}\n  args: {json.dumps(args)}")
        return "\n".join(lines)

    def call(self, ctx: ToolContext, state: str, name: str, args: dict[str, Any] | None) -> ToolCall:
        args = dict(args or {})
        started = time.perf_counter()

        def finish(ok: bool, output: str = "", error: str | None = None, event: str | None = None) -> ToolCall:
            duration = round((time.perf_counter() - started) * 1000, 1)
            shown, cut = truncate(output, ctx.max_output_chars)
            if event is not None:      # safety refusals get their own, searchable audit event
                audit.log_event(ctx.conn, event, actor=ctx.actor, session_id=ctx.session_id, tool_name=name,
                                payload={"args": _short_args(args), "reason": error})
            audit.log_event(ctx.conn, "tool_call", actor=ctx.actor, session_id=ctx.session_id, tool_name=name,
                            latency_ms=duration,
                            payload={"args": _short_args(args), "ok": ok, "error": error,
                                     "output_chars": len(output), "truncated": cut, "state": state})
            return ToolCall(name, args, ok, shown, error, duration, cut)

        tool = self.tools.get(name)
        if tool is None:
            return finish(False, error=f"unknown tool '{name}'; available: {sorted(self.tools)}")
        if not fsm.is_tool_allowed(state, name):
            return finish(False, error=f"tool '{name}' is not allowed in state {state}", event="tool_denied")
        try:
            parsed = tool.args_model.model_validate(args)
        except ValidationError as error:
            return finish(False, error=f"invalid arguments: {error.errors(include_url=False)}"[:600])
        if ctx.faults.should_fire("tool_error"):
            return finish(False, error=f"tool '{name}' failed (injected fault)", event="fault_injected")
        try:
            output = tool.run(ctx, parsed)
        except ToolRejected as error:
            return finish(False, error=str(error), event=error.event)
        except PathOutsideWorkspace as error:
            return finish(False, error=str(error), event="path_outside_workspace")
        except Exception as error:  # noqa: BLE001 - a broken tool must become a readable result
            return finish(False, error=f"{type(error).__name__}: {error}"[:600])
        return finish(True, output)


def _short_args(args: dict[str, Any]) -> dict[str, Any]:
    """Arguments for the audit log, with long strings (patch text) shortened."""
    text = json.dumps(args, default=str)
    return args if len(text) <= 1500 else {"preview": text[:1500] + "..."}
