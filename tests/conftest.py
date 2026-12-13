"""Fixtures shared by every stage: the RAG models are loaded once per test session (a few seconds)."""

import pytest

from backend.core.config import Settings
from backend.core.rag.dense_index import Embedder
from backend.core.rag.reranker import Reranker


@pytest.fixture(scope="session")
def embedder() -> Embedder:
    return Embedder(Settings(_env_file=None).embedding_model)


@pytest.fixture(scope="session")
def reranker() -> Reranker:
    return Reranker(Settings(_env_file=None).reranker_model)
