"""Shared fixtures for Stage 2. No test here may touch the network or the real .env."""

import sqlite3
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from pydantic import SecretStr

from backend.core import db
from backend.core.config import PROJECT_ROOT, Settings
from backend.core.rag.dense_index import DenseIndex, Embedder
from backend.core.rag.documents import load_knowledge_dir
from backend.core.rag.reranker import Reranker
from backend.core.rag.retriever import HybridRetriever

KNOWLEDGE_DIR = PROJECT_ROOT / "knowledge"


@pytest.fixture(autouse=True)
def no_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Any accidental real HTTP call fails the test loudly."""
    def refuse(*args: object, **kwargs: object) -> None:
        raise AssertionError("unit tests must not use the network")
    monkeypatch.setattr(httpx, "post", refuse)


def make_settings(tmp_path: Path, **overrides: object) -> Settings:
    values: dict[str, object] = {
        "app_db_path": tmp_path / "app.db",
        "rag_index_dir": tmp_path / "rag_index",
        "jwt_secret": SecretStr("unit-test-jwt-secret-0123456789abcdef"),
        "groq_api_key": SecretStr("test-key-not-real"),
        "password_hash_iterations": 1_000,   # fast for tests; production default is 600,000
        "llm_backoff_base_seconds": 0.5,
        "faults": "",
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return make_settings(tmp_path)


@pytest.fixture
def conn(settings: Settings) -> Iterator[sqlite3.Connection]:
    connection = db.connect(settings.app_db_path)
    db.init_db(connection)
    yield connection
    connection.close()


# ---- RAG: the embedding model is loaded once per test session (it takes a few seconds)
@pytest.fixture(scope="session")
def embedder() -> Embedder:
    return Embedder(Settings(_env_file=None).embedding_model)


@pytest.fixture(scope="session")
def reranker() -> Reranker:
    return Reranker(Settings(_env_file=None).reranker_model)


@pytest.fixture(scope="session")
def retriever(tmp_path_factory: pytest.TempPathFactory, embedder: Embedder, reranker: Reranker) -> HybridRetriever:
    docs = load_knowledge_dir(KNOWLEDGE_DIR)
    dense = DenseIndex.build_or_load(docs, embedder, tmp_path_factory.mktemp("rag_index"))
    return HybridRetriever(docs, embedder, dense, reranker)
