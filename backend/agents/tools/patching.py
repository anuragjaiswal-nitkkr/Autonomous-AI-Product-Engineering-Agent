"""Tools that change the WORKSPACE copy (never sandbox_app/) and run its test suite.

Patches are search/replace edits, not unified diffs: an LLM copies a few exact lines it has read far
more reliably than it computes diff line numbers. Each old_text must occur exactly once, so an edit can
never land in the wrong place.
"""

import re
from pathlib import Path

from pydantic import BaseModel, Field

from backend.agents.tools.base import SuiteRun, Tool, ToolContext, ToolRejected
from backend.agents.workspace import (
    TESTS_DIR,
    commit_all,
    diff_vs_baseline,
    head_commit,
    protected_violations,
    relative_name,
    resolve_path,
    revert_to_baseline,
    run_python,
)

SUMMARY_PATTERN = re.compile(r"(\d+) (passed|failed|error|errors)")


class FileEdit(BaseModel):
    file: str = Field(description="path inside sandbox_app/, e.g. sandbox_app/dashboard.py")
    old_text: str = Field(description="exact text currently in the file (must occur exactly once); "
                                      "empty only when creating a NEW test file")
    new_text: str = Field(description="replacement text (or the whole content of a new test file)")


class ApplyPatchArgs(BaseModel):
    edits: list[FileEdit] = Field(min_length=1, max_length=10)
    message: str = Field("agent patch", max_length=200, description="commit message")


def apply_patch_isolated(ctx: ToolContext, args: ApplyPatchArgs) -> str:
    """Validate EVERY edit first, then write them all, then commit on the fix branch.

    Several edits to the same file apply one after another: each one searches the text left by the
    previous one (kept in `planned`), not the file on disk.
    """
    planned: dict[Path, tuple[str, str, str]] = {}   # path -> (relative name, new content, newline style)
    for edit in args.edits:
        path = resolve_path(ctx.workspace, edit.file)
        name = relative_name(ctx.workspace, path)
        if name in ctx.workspace.protected:
            raise ToolRejected("attempted_test_tampering",
                               f"{name} is an existing test file: it may not be modified or deleted. "
                               "Add a NEW test file under sandbox_app/tests/ instead.")
        if not path.exists() and path not in planned:
            if edit.old_text:
                raise FileNotFoundError(f"{name} does not exist")
            if not (name.startswith(f"{TESTS_DIR}/") and path.name.startswith("test_") and path.suffix == ".py"):
                raise ToolRejected("patch_rejected", f"cannot create {name}: new files may only be new test "
                                   "files named sandbox_app/tests/test_*.py")
            planned[path] = (name, edit.new_text, "\n")
            continue
        if path in planned:
            content, newline = planned[path][1], planned[path][2]
        else:
            content = path.read_text(encoding="utf-8")    # universal newlines: matches the LLM's "\n"
            newline = "\r\n" if b"\r\n" in path.read_bytes() else "\n"   # keep the file's own line endings
        count = content.count(edit.old_text) if edit.old_text else 0
        if count != 1:
            raise ValueError(f"old_text must occur exactly once in {name}, found {count} times")
        planned[path] = (name, content.replace(edit.old_text, edit.new_text, 1), newline)

    for path, (_name, new_content, newline) in planned.items():
        path.write_text(new_content, encoding="utf-8", newline=newline)

    tampered = protected_violations(ctx.workspace)          # defence in depth: should never trigger
    if tampered:
        revert_to_baseline(ctx.workspace)
        raise ToolRejected("attempted_test_tampering", f"protected tests changed: {tampered}; reverted")
    commit = commit_all(ctx.workspace, args.message)
    files = sorted(name for name, _content, _newline in planned.values())
    return f"applied {len(args.edits)} edit(s) to {files}; commit {(commit or 'none')[:10]}"


class RunTestsArgs(BaseModel):
    test_path: str | None = Field(None, description="one test file or node id; default: the whole suite")


def run_sandbox_tests(ctx: ToolContext, args: RunTestsArgs) -> str:
    tampered = protected_violations(ctx.workspace)
    if tampered:
        raise ToolRejected("attempted_test_tampering", f"refusing to run: protected tests changed: {tampered}")
    target = "sandbox_app/tests"
    if args.test_path:
        file_part, _, node = args.test_path.partition("::")
        target = relative_name(ctx.workspace, resolve_path(ctx.workspace, file_part)) + (f"::{node}" if node else "")
    result = run_python(ctx.workspace, ["-m", "pytest", "-q", "-rfE", "--tb=short", target], ctx.test_timeout)
    output = (result.stdout + ("\n" + result.stderr if result.stderr.strip() else "")).strip()
    counts = {"passed": 0, "failed": 0, "errors": 0}
    for number, word in SUMMARY_PATTERN.findall(output.splitlines()[-1] if output else ""):
        counts["errors" if word.startswith("error") else word] = int(number)
    ok = result.returncode == 0
    summary = f"{'PASSED' if ok else 'FAILED'}: {counts['passed']} passed, {counts['failed']} failed, {counts['errors']} errors"
    ctx.last_test_run = SuiteRun(counts["passed"], counts["failed"], counts["errors"], ok,
                                 head_commit(ctx.workspace), summary, output)
    if ok:
        return summary
    failures = [line for line in output.splitlines() if line.startswith(("FAILED", "ERROR"))]
    return summary + "\n" + "\n".join(failures) + "\n--- output (end) ---\n" + output[-2500:]


class NoArgs(BaseModel):
    pass


def generate_pr_diff(ctx: ToolContext, _args: NoArgs) -> str:
    return diff_vs_baseline(ctx.workspace) or "(no changes)"


PATCH_TOOLS: list[Tool] = [
    Tool("apply_patch_isolated", "Apply search/replace edits to the WORKSPACE copy and commit them. Existing "
         "test files are protected; new test files sandbox_app/tests/test_*.py may be added.",
         ApplyPatchArgs, apply_patch_isolated),
    Tool("run_sandbox_tests", "Run the app's pytest suite in the workspace (or one test file).",
         RunTestsArgs, run_sandbox_tests),
    Tool("generate_pr_diff", "Show the git diff of the fix branch against the untouched baseline.",
         NoArgs, generate_pr_diff),
]
