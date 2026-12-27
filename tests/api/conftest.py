"""API test fixtures: FastAPI TestClient over a temporary database, a scripted FakeLLM, a fixed clock.
No network, no API key, never touches runtime/app.db.

Note: TestClient runs background tasks BEFORE it returns from the request, so in these tests a turn is
already finished when POST returns 202. Turns "in progress" are simulated by inserting their row.
"""

import sqlite3
from collections.abc import Callable, Iterator
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from backend.api.dependencies import LLMProvider, Services
from backend.api.main import create_app
from backend.core import db
from backend.core.config import Settings
from backend.core.llm import FakeLLM, LLMClient
from backend.core.rag.dense_index import Embedder
from backend.core.rag.reranker import Reranker
from tests.stage2.conftest import make_settings

PASSWORDS = {"ops_user": "ops-demo-pass", "pm_stakeholder": "pm-demo-pass", "engineer": "eng-demo-pass",
             "admin": "admin-demo-pass"}
START = datetime(2026, 12, 13, 4, 30, tzinfo=timezone.utc)   # 10:00 IST


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("unit tests must not use the network")
    monkeypatch.setattr(httpx, "post", refuse)


class Clock:
    def __init__(self) -> None:
        self.current = START

    def __call__(self) -> datetime:
        return self.current

    def advance(self, minutes: int) -> None:
        self.current += timedelta(minutes=minutes)


class ScriptedLLM:
    """Test LLM provider: ONE FakeLLM, shared by all sessions, answering from `replies` in order."""
    mode = "fake"

    def __init__(self, replies: list[str] | None = None) -> None:
        self.client = FakeLLM(responses=list(replies or []), cache_enabled=False)

    def client_for(self, conn: sqlite3.Connection, session_id: int, text: str) -> LLMClient:
        self.client.conn = conn
        return self.client


@dataclass
class Api:
    client: TestClient
    services: Services
    clock: Clock
    tokens: dict[str, str] = field(default_factory=dict)

    def headers(self, username: str) -> dict[str, str]:
        if username not in self.tokens:
            response = self.client.post("/auth/login", json={"username": username, "password": PASSWORDS[username]})
            assert response.status_code == 200, response.text
            self.tokens[username] = response.json()["access_token"]
        return {"Authorization": f"Bearer {self.tokens[username]}"}

    def get(self, url: str, as_user: str, **kwargs: Any) -> httpx.Response:
        return self.client.get(url, headers=self.headers(as_user), **kwargs)

    def post(self, url: str, as_user: str, body: dict[str, Any] | None = None) -> httpx.Response:
        return self.client.post(url, headers=self.headers(as_user), json=body or {})

    def new_session(self, as_user: str, title: str = "test request", as_of: str | None = None) -> int:
        response = self.post("/sessions", as_user, {"title": title, "as_of": as_of})
        assert response.status_code == 201, response.text
        return int(response.json()["id"])

    def send(self, session_id: int, as_user: str, text: str) -> dict[str, Any]:
        """POST a message (expects 202), then poll the turn until it is finished; returns the turn."""
        response = self.post(f"/sessions/{session_id}/messages", as_user, {"text": text})
        assert response.status_code == 202, response.text
        return self.wait(response.json()["poll"], as_user)

    def wait(self, poll_url: str, as_user: str, attempts: int = 50) -> dict[str, Any]:
        for _ in range(attempts):
            turn = self.get(poll_url, as_user).json()
            if turn["status"] in ("done", "failed"):
                return turn
        raise AssertionError(f"turn did not finish: {turn}")

    def db(self) -> sqlite3.Connection:
        return db.connect(self.services.settings.app_db_path)


@pytest.fixture(scope="session")
def api_rag_index_dir(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return tmp_path_factory.mktemp("api_rag_index")


@pytest.fixture
def api_settings(tmp_path: Path, api_rag_index_dir: Path) -> Settings:
    return make_settings(tmp_path, workspaces_dir=tmp_path / "workspaces", rag_index_dir=api_rag_index_dir)


@pytest.fixture
def start_api(api_settings: Settings, embedder: Embedder, reranker: Reranker) -> Iterator[Callable[..., Api]]:
    """start_api(llm) -> a running app (startup done). Call it again on the same database to 'restart'."""
    stack = ExitStack()

    def start(llm: LLMProvider | None = None, clock: Clock | None = None, no_llm: bool = False) -> Api:
        clock = clock or Clock()
        provider = None if no_llm else (llm if llm is not None else ScriptedLLM())
        services = Services(settings=api_settings, embedder=embedder, reranker=reranker, llm=provider, now=clock)
        client = stack.enter_context(TestClient(create_app(services)))   # `with` runs the startup
        return Api(client, services, clock)

    yield start
    stack.close()


@pytest.fixture
def api(start_api: Callable[..., Api]) -> Api:
    return start_api()
