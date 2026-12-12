"""Recovery helpers for database errors and tool errors.

Both helpers follow the same rule: a failure is detected, audit-logged, handled
(retry, or a clear error result), and never swallowed silently.
"""

import sqlite3
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, TypeVar

from backend.core import audit
from backend.core.faults import FaultInjector, InjectedFault

T = TypeVar("T")


class DatabaseUnavailable(Exception):
    """The database kept failing after all retries."""


def call_with_db_retry(
    conn: sqlite3.Connection,
    operation: Callable[[], T],
    faults: FaultInjector | None = None,
    *,
    attempts: int = 3,
    backoff_seconds: float = 0.05,
    sleep: Callable[[float], None] = time.sleep,
    actor: str = "system",
) -> T:
    """Run a database operation, retrying on sqlite3.OperationalError (e.g. 'database is locked')."""
    for attempt in range(1, attempts + 1):
        try:
            if faults is not None and faults.should_fire("db_error"):
                raise sqlite3.OperationalError("database is locked (injected fault)")
            result = operation()
        except sqlite3.OperationalError as error:
            audit.log_event(conn, "fault_detected", actor=actor,
                            payload={"fault": "db_error", "attempt": attempt, "error": str(error)})
            if attempt == attempts:
                audit.log_event(conn, "fault_unrecovered", actor=actor,
                                payload={"fault": "db_error", "attempts": attempts})
                raise DatabaseUnavailable(f"database failed after {attempts} attempts: {error}") from error
            sleep(backoff_seconds * 2 ** (attempt - 1))
            continue
        if attempt > 1:
            audit.log_event(conn, "fault_recovered", actor=actor,
                            payload={"fault": "db_error", "recovered_by": "retry", "attempts": attempt})
        return result
    raise AssertionError("unreachable")


@dataclass(frozen=True)
class ToolResult:
    ok: bool
    tool_name: str
    output: Any = None
    error: str | None = None


def run_tool(
    conn: sqlite3.Connection | None,
    tool_name: str,
    tool: Callable[..., Any],
    kwargs: dict[str, Any] | None = None,
    faults: FaultInjector | None = None,
    *,
    actor: str = "agent",
    session_id: int | None = None,
) -> ToolResult:
    """Call a tool and ALWAYS return a ToolResult. A failing tool becomes ok=False with a clear error.

    This lets the agent see "the tool failed because X" and decide what to do next,
    instead of the whole run crashing.
    """
    try:
        if faults is not None and faults.should_fire("tool_error"):
            raise InjectedFault(f"tool '{tool_name}' failed (injected fault)")
        output = tool(**(kwargs or {}))
    except Exception as error:  # noqa: BLE001 - any tool failure must become a clear result
        message = f"{type(error).__name__}: {error}"
        audit.log_event(conn, "tool_error", actor=actor, session_id=session_id, tool_name=tool_name,
                        payload={"error": message, "injected": isinstance(error, InjectedFault)})
        return ToolResult(ok=False, tool_name=tool_name, error=message)

    audit.log_event(conn, "tool_call", actor=actor, session_id=session_id, tool_name=tool_name)
    return ToolResult(ok=True, tool_name=tool_name, output=output)
