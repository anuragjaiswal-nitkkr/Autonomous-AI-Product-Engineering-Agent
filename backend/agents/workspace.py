"""The bug agent's isolated workspace: a private copy of sandbox_app/ per session, under git.

    runtime/workspaces/<session_id>/
        sandbox_app/          copy of the real app (the ONLY place the agent may edit)
        pytest.ini            stops pytest from picking up the project's own config
        runtime/sandbox.db    seeded database for read-only investigation queries (git-ignored)
        .git                  baseline commit on main, work on branch fix/<session_id>

The real sandbox_app/ is never modified at runtime. Existing test files are "protected": their
sha256 hashes are stored in OUR database (table workspaces) when the workspace is created, and
protected_violations() compares the files against them. Because the hashes live outside the workspace,
nothing the agent writes inside the workspace can change what counts as "the original tests".
"""

import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path, PurePosixPath, PureWindowsPath

from backend.core import audit
from backend.core.config import PROJECT_ROOT

SOURCE_APP_DIR: Path = PROJECT_ROOT / "sandbox_app"
APP_DIR_NAME = "sandbox_app"
TESTS_DIR = f"{APP_DIR_NAME}/tests"
GIT_IDENTITY = ("-c", "user.name=bug-agent", "-c", "user.email=bug-agent@localhost")


class WorkspaceError(Exception):
    pass


class PathOutsideWorkspace(WorkspaceError):
    pass


@dataclass(frozen=True)
class Workspace:
    session_id: int
    root: Path
    branch: str
    baseline: str                  # commit id of the untouched copy
    protected: dict[str, str]      # "sandbox_app/tests/test_x.py" -> sha256

    @property
    def app_dir(self) -> Path:
        return self.root / APP_DIR_NAME

    @property
    def db_path(self) -> Path:
        return self.root / "runtime" / "sandbox.db"


# ------------------------------------------------------------------ subprocess helpers
# The only environment variables a child process gets. An allowlist, not a blocklist: a secret we did not
# think of (GROQ_API_KEY, JWT_SECRET, a cloud token) is left out by default. Patch tests run code an LLM wrote.
ALLOWED_ENV: tuple[str, ...] = (
    "PATH", "LANG", "LC_ALL",                       # find git, text encoding
    "HOME", "USERPROFILE",                          # git looks for its global config here
    "TMPDIR", "TEMP", "TMP",                        # pytest's tmp_path
    "SYSTEMROOT",                                   # Windows: Python cannot start properly without it
)


def child_environment() -> dict[str, str]:
    env = {name: os.environ[name] for name in ALLOWED_ENV if name in os.environ}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def run_command(args: list[str], cwd: Path, timeout: float,
                env: dict[str, str] | None = None) -> subprocess.CompletedProcess:
    """Run a command (argument list, never a shell string) and capture its output. Windows-safe.
    env=None gives it only child_environment(); a caller must pass more on purpose."""
    env = child_environment() if env is None else env
    try:
        return subprocess.run(args, cwd=cwd, env=env, capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired as error:
        output = (error.stdout or "") if isinstance(error.stdout, str) else ""
        return subprocess.CompletedProcess(args, returncode=-1, stdout=output,
                                           stderr=f"timed out after {timeout:.0f}s")


def git(root: Path, *args: str, timeout: float = 60) -> str:
    result = run_command(["git", *GIT_IDENTITY, *args], root, timeout)
    if result.returncode != 0:
        raise WorkspaceError(f"git {' '.join(args)} failed: {result.stderr.strip()[:300]}")
    return result.stdout.strip()


def run_python(workspace: Workspace, args: list[str], timeout: float) -> subprocess.CompletedProcess:
    """Run the venv's Python inside the workspace (so `import sandbox_app` finds the COPY)."""
    return run_command([sys.executable, *args], workspace.root, timeout)


# ------------------------------------------------------------------ creation / loading
def _hash_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _test_files(root: Path) -> dict[str, str]:
    tests_dir = root / TESTS_DIR
    return {path.relative_to(root).as_posix(): _hash_file(path)
            for path in sorted(tests_dir.rglob("*")) if path.is_file() and "__pycache__" not in path.parts}


def create_workspace(
    conn: sqlite3.Connection, session_id: int, base_dir: Path, source_dir: Path = SOURCE_APP_DIR,
    timeout: float = 120,
) -> Workspace:
    """Copy sandbox_app/ into base_dir/<session_id>, commit a baseline, branch fix/<session_id>, seed the DB."""
    root = (base_dir / str(session_id)).resolve()
    if root.exists():
        remove_tree(root)
    root.mkdir(parents=True)
    shutil.copytree(source_dir, root / APP_DIR_NAME, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    (root / "pytest.ini").write_text("[pytest]\naddopts = -p no:cacheprovider\n", encoding="utf-8")
    (root / ".gitignore").write_text("runtime/\n__pycache__/\n*.pyc\n", encoding="utf-8")

    git(root, "init", "-q", "-b", "main")
    git(root, "config", "core.autocrlf", "false")    # keep file bytes exactly as copied
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", f"baseline: copy of sandbox_app for session {session_id}")
    baseline = git(root, "rev-parse", "HEAD")
    branch = f"fix/{session_id}"
    git(root, "checkout", "-q", "-b", branch)

    workspace = Workspace(session_id, root, branch, baseline, _test_files(root))
    seeded = run_python(workspace, ["-m", "sandbox_app", "--db", str(workspace.db_path), "seed"], timeout)
    if seeded.returncode != 0:
        raise WorkspaceError(f"seeding the workspace database failed: {seeded.stderr.strip()[:300]}")

    conn.execute(
        "INSERT OR REPLACE INTO workspaces (session_id, path, branch, baseline_commit, protected_json) "
        "VALUES (?, ?, ?, ?, ?)",
        (session_id, str(root), branch, baseline, json.dumps(workspace.protected)),
    )
    audit.log_event(conn, "workspace_created", actor="bug_agent", session_id=session_id,
                    payload={"path": str(root), "branch": branch, "baseline": baseline[:12],
                             "protected_tests": len(workspace.protected)})
    return workspace


def load_workspace(conn: sqlite3.Connection, session_id: int) -> Workspace | None:
    row = conn.execute("SELECT * FROM workspaces WHERE session_id = ?", (session_id,)).fetchone()
    if row is None or not Path(row["path"]).exists():
        return None
    return Workspace(session_id, Path(row["path"]), row["branch"], row["baseline_commit"],
                     json.loads(row["protected_json"]))


def get_or_create_workspace(conn: sqlite3.Connection, session_id: int, base_dir: Path) -> Workspace:
    return load_workspace(conn, session_id) or create_workspace(conn, session_id, base_dir)


def _make_writable_and_retry(function, path, _exc_info) -> None:  # type: ignore[no-untyped-def]
    """Windows: git marks some files read-only; make them writable so rmtree can delete them."""
    os.chmod(path, 0o700)
    function(path)


def remove_tree(path: Path) -> None:
    """Delete a folder that may contain git repositories (see _make_writable_and_retry)."""
    shutil.rmtree(path, onerror=_make_writable_and_retry)


# ------------------------------------------------------------------ safety checks
def resolve_path(workspace: Workspace, relative: str) -> Path:
    """Map a path given by the LLM to a file inside the workspace copy, or refuse.

    Accepts "sandbox_app/dashboard.py" or "dashboard.py". Absolute paths and anything that resolves
    outside <workspace>/sandbox_app (e.g. "../../backend/core/config.py") raise PathOutsideWorkspace.
    """
    raw = relative.strip()
    text = raw.replace("\\", "/")
    # Absolute on EITHER OS: "/etc/passwd" (POSIX), "C:/x" or "C:x" (drive), "//server/share" (UNC).
    # On Windows Path("/etc/passwd").is_absolute() is False, so both flavours are checked explicitly.
    if (not text or text.startswith("/") or ":" in text
            or PurePosixPath(text).is_absolute() or PureWindowsPath(raw).is_absolute() or PureWindowsPath(raw).drive):
        raise PathOutsideWorkspace(f"'{relative}' is not a relative path inside the workspace")
    if not text.startswith(f"{APP_DIR_NAME}/"):
        text = f"{APP_DIR_NAME}/{text}"
    target = (workspace.root / text).resolve()
    if not target.is_relative_to(workspace.app_dir.resolve()):
        raise PathOutsideWorkspace(f"'{relative}' resolves outside the workspace copy of sandbox_app/")
    return target


def relative_name(workspace: Workspace, path: Path) -> str:
    return path.resolve().relative_to(workspace.root.resolve()).as_posix()


def protected_violations(workspace: Workspace) -> list[str]:
    """Existing test files that were modified or deleted since the workspace was created."""
    problems = []
    for name, expected in workspace.protected.items():
        path = workspace.root / name
        if not path.exists():
            problems.append(f"deleted: {name}")
        elif _hash_file(path) != expected:
            problems.append(f"modified: {name}")
    return problems


# ------------------------------------------------------------------ git operations
def head_commit(workspace: Workspace) -> str:
    return git(workspace.root, "rev-parse", "HEAD")


def commit_all(workspace: Workspace, message: str) -> str | None:
    """Commit every change on the fix branch. Returns the commit id, or None if nothing changed."""
    git(workspace.root, "add", "-A")
    if not git(workspace.root, "status", "--porcelain"):
        return None
    git(workspace.root, "commit", "-q", "-m", message)
    return head_commit(workspace)


def revert_to_baseline(workspace: Workspace) -> None:
    """Throw away every change on the fix branch: back to the untouched copy (the seeded DB is kept)."""
    git(workspace.root, "reset", "-q", "--hard", workspace.baseline)
    git(workspace.root, "clean", "-q", "-fd")


def diff_vs_baseline(workspace: Workspace) -> str:
    return git(workspace.root, "diff", workspace.baseline, "HEAD")
