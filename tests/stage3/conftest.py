"""Stage 3 fixtures. FakeLLM only: no network, no API key."""

import sqlite3
from collections.abc import Callable, Iterator
from datetime import date
from pathlib import Path

import httpx
import pytest

from backend.core import auth, db
from backend.core.config import Settings
from backend.core.llm import FakeLLM, LLMClient
from backend.core.rag.dense_index import Embedder
from backend.core.rag.documents import seed_knowledge
from backend.engine.knowledge import KnowledgeBase
from backend.engine.orchestrator import Orchestrator
from tests.stage2.conftest import KNOWLEDGE_DIR, make_settings

TODAY = date(2026, 12, 13)


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("unit tests must not use the network")
    monkeypatch.setattr(httpx, "post", refuse)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path)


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
    return {user.username: user for user in auth.seed_demo_users(conn, settings)}


@pytest.fixture(scope="session")
def rag_index_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("stage3_rag_index")


@pytest.fixture
def knowledge(conn: sqlite3.Connection, embedder: Embedder, rag_index_dir: Path) -> KnowledgeBase:
    return KnowledgeBase(conn, embedder, rag_index_dir)


@pytest.fixture
def make_orchestrator(conn: sqlite3.Connection, knowledge: KnowledgeBase) -> Callable[..., Orchestrator]:
    def build(llm: LLMClient, max_rounds: int = 3) -> Orchestrator:
        return Orchestrator(conn, llm, knowledge, today=lambda: TODAY, max_rounds=max_rounds)
    return build


def fake_llm(conn: sqlite3.Connection, *responses: str) -> FakeLLM:
    """Scripted LLM: returns `responses` in order. Cache off so every call is consumed explicitly."""
    return FakeLLM(responses=list(responses), conn=conn, cache_enabled=False)


def events(conn: sqlite3.Connection, session_id: int | None = None) -> list[str]:
    if session_id is None:
        rows = conn.execute("SELECT event_type FROM audit_logs ORDER BY id").fetchall()
    else:
        rows = conn.execute("SELECT event_type FROM audit_logs WHERE session_id = ? ORDER BY id",
                            (session_id,)).fetchall()
    return [row["event_type"] for row in rows]
