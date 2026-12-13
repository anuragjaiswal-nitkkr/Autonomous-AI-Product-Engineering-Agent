"""Stage 4 fixtures: scripted FakeLLM, but REAL tools, workspaces and pytest runs. No network, no API key."""

import hashlib
import sqlite3
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path

import httpx
import pytest

from backend.agents.bug_agent import BugAgent, set_session_as_of
from backend.core import auth, db
from backend.core.config import PROJECT_ROOT, Settings
from backend.core.faults import FaultInjector
from backend.core.llm import LLMClient
from backend.core.rag.dense_index import Embedder
from backend.core.rag.documents import seed_knowledge
from backend.engine import fsm, memory
from backend.engine.classifier import Classification, save_classification
from backend.engine.knowledge import KnowledgeBase
from tests.stage2.conftest import KNOWLEDGE_DIR, make_settings

TODAY = date(2026, 12, 13)
SANDBOX_DIR = PROJECT_ROOT / "sandbox_app"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("unit tests must not use the network")
    monkeypatch.setattr(httpx, "post", refuse)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path, workspaces_dir=tmp_path / "workspaces")


@pytest.fixture
def conn(settings: Settings) -> Iterator[sqlite3.Connection]:
    connection = db.connect(settings.app_db_path)
    db.init_db(connection)
    auth.seed_demo_users(connection, settings)
    seed_knowledge(connection, KNOWLEDGE_DIR)
    yield connection
    connection.close()


@pytest.fixture
def users(conn: sqlite3.Connection, settings: Settings) -> dict[str, auth.User]:
    return {user.role: user for user in auth.seed_demo_users(conn, settings)}


@pytest.fixture(scope="session")
def rag_index_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("stage4_rag_index")


@pytest.fixture
def knowledge(conn: sqlite3.Connection, embedder: Embedder, rag_index_dir: Path) -> KnowledgeBase:
    return KnowledgeBase(conn, embedder, rag_index_dir)


@pytest.fixture
def faults() -> FaultInjector:
    return FaultInjector()


@pytest.fixture
def make_agent(conn: sqlite3.Connection, knowledge: KnowledgeBase, settings: Settings,
               faults: FaultInjector) -> Callable[..., BugAgent]:
    def build(llm: LLMClient, progress: Callable[[str], None] | None = None, **overrides: object) -> BugAgent:
        agent_settings = settings.model_copy(update=overrides) if overrides else settings
        return BugAgent(conn, llm, knowledge, agent_settings, today=lambda: TODAY, faults=faults,
                        progress=progress)
    return build


def start_session(conn: sqlite3.Connection, user: auth.User, request: str, label: str = "bug",
                  as_of: date | None = None) -> int:
    """A session that Stage 3 already clarified and classified: NEW -> CLARIFYING -> CLASSIFIED -> INVESTIGATING."""
    session_id = int(conn.execute("INSERT INTO sessions (user_id, title) VALUES (?, ?)",
                                  (user.id, request[:60])).lastrowid)
    memory.add_message(conn, session_id, "user", request)
    classification = Classification(label=label, confidence=0.9, rationale="test setup", evidence=[],
                                    duplicate_of=None, alternative_label=None, separating_question=None)
    save_classification(conn, session_id, classification, "classifier", "test setup")
    for state in ("CLARIFYING", "CLASSIFIED", "INVESTIGATING"):
        fsm.transition(conn, session_id, state, "test", "test setup")
    if as_of is not None:
        set_session_as_of(conn, session_id, as_of, "test")
    return session_id


def events(conn: sqlite3.Connection, session_id: int) -> list[str]:
    rows = conn.execute("SELECT event_type FROM audit_logs WHERE session_id = ? ORDER BY id", (session_id,)).fetchall()
    return [row["event_type"] for row in rows]


def tree_hash(root: Path) -> str:
    """One hash of every file under root (names + bytes), ignoring Python caches."""
    digest = hashlib.sha256()
    for path in sorted(root.rglob("*")):
        if path.is_file() and "__pycache__" not in path.parts and path.suffix != ".pyc":
            digest.update(path.relative_to(root).as_posix().encode())
            digest.update(path.read_bytes())
    return digest.hexdigest()
