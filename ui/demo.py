"""PUBLIC_DEMO=true: many anonymous visitors on one Streamlit server, each with their OWN data.

    runtime/demo/visitors/<random id>/     one folder per browser session
        demo.db, rag_index/                copied from a prepared template (fast: no re-seeding)
        workspaces/                        the bug agent's copies of sandbox_app/
        last_used                          time of the visitor's last action

- Separation: a visitor's DirectBackend only knows its own folder. The random id stays in that browser
  session's server memory; it is never in the URL. Only the embedding model is shared.
- Replay only: the Groq key is removed from the settings and the client is always built offline, so a live
  call is impossible here, not just hidden.
- One heavy run at a time (one_run): small free servers. Other visitors wait and see "please wait".
- Cleanup (each time a new visitor arrives): folders idle longer than IDLE_LIMIT are deleted, but never one
  whose run is active or waiting. Marking a run and deleting a folder both need self._lock, so a run cannot
  start in the middle of a delete.
"""

import logging
import secrets
import shutil
import tempfile
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from backend.agents.workspace import remove_tree
from backend.core.auth import User
from backend.core.config import Settings
from backend.core.rag.dense_index import Embedder
from backend.core.rag.reranker import Reranker
from ui.client_base import DEMO_EXPIRED, JSON, PLEASE_WAIT, STILL_BUSY, ClientError, Progress
from ui.direct_client import DirectBackend, DirectClient

logger = logging.getLogger("ui.demo")

IDLE_LIMIT = timedelta(hours=2)
EXPIRED_TEXT = DEMO_EXPIRED.format(hours=int(IDLE_LIMIT.total_seconds() // 3600))
LAST_USED = "last_used"


@dataclass(frozen=True)
class Visitor:
    id: str
    backend: DirectBackend


class DemoVisitors:
    """Built ONCE per Streamlit server (st.cache_resource); shared by all visitors' threads."""

    def __init__(self, settings: Settings, embedder: Embedder, reranker: Reranker, now: Callable[[], datetime],
                 visitors_dir: Path, wait_step_s: float = 1.0, max_wait_s: float = 600.0) -> None:
        # No key, no real GitHub PRs, no second model in memory: whatever the server's settings say.
        self.settings = settings.model_copy(update={"groq_api_key": None, "github_pr_enabled": False,
                                                    "reranker_enabled": False})
        self.embedder, self.reranker, self.now, self.visitors_dir = embedder, reranker, now, visitors_dir
        self.wait_step_s, self.max_wait_s = wait_step_s, max_wait_s
        self._lock = threading.Lock()          # guards _in_use and every delete
        self._in_use: set[str] = set()         # visitors whose run is active or waiting: never deleted
        self._run_slot = threading.Lock()      # held by the one heavy run
        self._template = tempfile.TemporaryDirectory(prefix="demo-template-")   # removed when the server stops
        self._backend(Path(self._template.name))      # tables, demo users, documents, index; loads the model

    def _backend(self, folder: Path) -> DirectBackend:
        settings = self.settings.model_copy(update={
            "app_db_path": folder / "demo.db", "rag_index_dir": folder / "rag_index",
            "workspaces_dir": folder / "workspaces"})
        return DirectBackend(settings, self.embedder, self.reranker, now=self.now)

    # ------------------------------------------------------------------ visitors
    def open(self) -> Visitor:
        """A new visitor with empty, private data. Old visitors' data is cleaned up first."""
        self.cleanup()
        visitor_id = secrets.token_hex(16)
        folder = self.visitors_dir / visitor_id
        folder.mkdir(parents=True)
        self._write_last_used(folder)          # first, so another cleanup never sees a folder without it
        shutil.copytree(self._template.name, folder, dirs_exist_ok=True)
        return Visitor(visitor_id, self._backend(folder))

    def touch(self, visitor_id: str) -> bool:
        """Called on every page run: the visitor is active. False if their data was already deleted."""
        with self._lock:
            return self._touch(visitor_id)

    def _touch(self, visitor_id: str) -> bool:
        folder = self.visitors_dir / visitor_id
        if not (folder / LAST_USED).exists():
            return False
        self._write_last_used(folder)
        return True

    def _write_last_used(self, folder: Path) -> None:
        (folder / LAST_USED).write_text(self.now().isoformat(), encoding="utf-8")

    def _is_idle(self, folder: Path) -> bool:
        try:
            last_used = datetime.fromisoformat((folder / LAST_USED).read_text(encoding="utf-8"))
        except (OSError, ValueError):          # a delete that stopped half-way: finish it
            return True
        return self.now() - last_used > IDLE_LIMIT

    def cleanup(self) -> list[str]:
        """Delete idle visitors' folders (also those left by an earlier server). Returns the deleted ids."""
        if not self.visitors_dir.exists():
            return []
        deleted = []
        for folder in sorted(p for p in self.visitors_dir.iterdir() if p.is_dir()):
            with self._lock:                   # per folder, so a starting run never waits for the whole cleanup
                if folder.name in self._in_use or not self._is_idle(folder):
                    continue
                try:
                    (folder / LAST_USED).unlink(missing_ok=True)   # from now on touch() says "deleted"
                    remove_tree(folder)
                    deleted.append(folder.name)
                except OSError as error:       # e.g. a file still open on Windows: the next cleanup retries
                    logger.warning("could not delete demo data yet: %s", type(error).__name__)
        return deleted

    # ------------------------------------------------------------------ one heavy run at a time
    @contextmanager
    def one_run(self, visitor_id: str, progress: Progress | None = None) -> Iterator[None]:
        with self._lock:
            if not self._touch(visitor_id):
                raise ClientError("demo_expired", EXPIRED_TEXT)
            self._in_use.add(visitor_id)
        try:
            self._wait_for_slot(progress)
            try:
                yield
            finally:
                self._run_slot.release()
        finally:                               # also when Streamlit stops the script (closed tab, new click)
            with self._lock:
                self._touch(visitor_id)
                self._in_use.discard(visitor_id)

    def _wait_for_slot(self, progress: Progress | None) -> None:
        if self._run_slot.acquire(blocking=False):
            return
        waited = 0.0
        while waited < self.max_wait_s:
            if progress:
                progress(PLEASE_WAIT)
            if self._run_slot.acquire(timeout=self.wait_step_s):
                return
            waited += self.wait_step_s
        raise ClientError("busy", STILL_BUSY)

    def client(self, visitor: Visitor, username: str) -> "DemoClient":
        return DemoClient(self, visitor, visitor.backend.users[username])


class DemoClient(DirectClient):
    """DirectClient on ONE visitor's data, always with recorded answers, heavy work one at a time."""

    def __init__(self, visitors: DemoVisitors, visitor: Visitor, user: User) -> None:
        super().__init__(visitor.backend.services(offline=True), user)
        self.visitors, self.visitor = visitors, visitor

    def info(self) -> JSON:
        return {**super().info(), "public_demo": True}

    def send(self, session_id: int, text: str, progress: Progress | None = None) -> JSON:
        with self.visitors.one_run(self.visitor.id, progress):
            return super().send(session_id, text, progress)

    def decide(self, approval_id: int, decision: str, comment: str = "",
               progress: Progress | None = None) -> JSON:
        if decision != "reject":               # approving only saves a decision; rejecting can start a run
            return super().decide(approval_id, decision, comment, progress)
        with self.visitors.one_run(self.visitor.id, progress):
            return super().decide(approval_id, decision, comment, progress)
