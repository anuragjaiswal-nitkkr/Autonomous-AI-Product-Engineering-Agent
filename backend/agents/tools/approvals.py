"""Tools that ASK humans: they create approval rows and never apply anything themselves."""

import json
import os
from typing import Any

from pydantic import BaseModel, Field

from backend.agents.tools.base import Tool, ToolContext, ToolRejected
from backend.agents.workspace import diff_vs_baseline, head_commit, protected_violations, run_command

MAX_DIFF_CHARS = 50_000

# Compliance: the calling window itself is never proposed for change (COMP-001). Enforced here, in code.
FORBIDDEN_CONFIG_KEYS: frozenset[tuple[str, str]] = frozenset({
    ("dialer", "calling_window_start_hour"),
    ("dialer", "calling_window_end_hour"),
    ("dialer", "timezone"),
})


class PullRequestArgs(BaseModel):
    title: str = Field(max_length=120)
    body: str = Field(max_length=4000)


def create_pull_request(ctx: ToolContext, args: PullRequestArgs) -> str:
    """Record the fix branch as a PR awaiting engineer approval. Only for a green suite on the current commit."""
    tampered = protected_violations(ctx.workspace)
    if tampered:
        raise ToolRejected("attempted_test_tampering", f"protected tests changed: {tampered}")
    run = ctx.last_test_run
    head = head_commit(ctx.workspace)
    if run is None or not run.ok or run.commit != head:
        raise ToolRejected("pr_rejected", "a pull request needs a PASSING full test run on the current commit")
    diff = diff_vs_baseline(ctx.workspace)
    if not diff:
        raise ToolRejected("pr_rejected", "there are no changes to propose")
    payload = {
        "title": args.title, "body": args.body, "branch": ctx.workspace.branch,
        "baseline": ctx.workspace.baseline, "head": head, "workspace": str(ctx.workspace.root),
        "diff": diff[:MAX_DIFF_CHARS], "tests": {"passed": run.passed, "failed": run.failed, "summary": run.summary},
        "investigation_report": json.loads(ctx.report_json) if ctx.report_json else None,
    }
    cursor = ctx.conn.execute(
        "INSERT INTO approvals (session_id, kind, payload_json, requested_by) VALUES (?, 'pr', ?, ?)",
        (ctx.session_id, json.dumps(payload), ctx.actor))
    note = ""
    if ctx.github_pr_enabled:   # OFF by default; the workspace has no remote unless someone adds one
        result = run_command(["gh", "pr", "create", "--draft", "--title", args.title, "--body", args.body,
                              "--head", ctx.workspace.branch], ctx.workspace.root, timeout=60,
                             env=dict(os.environ))   # gh is trusted and needs its own login
        note = f"; GitHub: {(result.stdout or result.stderr).strip()[:200]}"
    return f"pull request recorded as approval #{cursor.lastrowid} (pending engineer review){note}"


class ConfigChangeArgs(BaseModel):
    name: str = Field(description="config.json section, e.g. dialer or notifications")
    key: str
    new_value: Any
    justification: str = Field(max_length=2000)
    policy_refs: list[str] = Field(default_factory=list, description="e.g. ['COMP-001']")


def propose_config_change(ctx: ToolContext, args: ConfigChangeArgs) -> str:
    """Create an admin approval request for a config change. The change is NOT applied."""
    if (args.name, args.key) in FORBIDDEN_CONFIG_KEYS:
        raise ToolRejected("forbidden_config_change",
                           f"{args.name}.{args.key} may never be changed by the agent (compliance)")
    config = json.loads((ctx.workspace.app_dir / "config.json").read_text(encoding="utf-8"))
    section = config.get(args.name)
    if not isinstance(section, dict) or args.key not in section:
        raise KeyError(f"config has no {args.name}.{args.key}")
    if section[args.key] == args.new_value:
        raise ValueError(f"{args.name}.{args.key} is already {args.new_value!r}")
    payload = {"section": args.name, "key": args.key, "current_value": section[args.key],
               "new_value": args.new_value, "justification": args.justification,
               "policy_refs": args.policy_refs, "as_of": ctx.as_of.isoformat()}
    cursor = ctx.conn.execute(
        "INSERT INTO approvals (session_id, kind, payload_json, requested_by) VALUES (?, 'config_change', ?, ?)",
        (ctx.session_id, json.dumps(payload), ctx.actor))
    return (f"config change proposal #{cursor.lastrowid}: {args.name}.{args.key} "
            f"{section[args.key]!r} -> {args.new_value!r}, pending ADMIN approval (not applied)")


APPROVAL_TOOLS: list[Tool] = [
    Tool("create_pull_request", "Record the tested fix branch as a pull request for engineer approval.",
         PullRequestArgs, create_pull_request),
    Tool("propose_config_change", "Ask an admin to approve a config change (never applied by the agent).",
         ConfigChangeArgs, propose_config_change),
]
