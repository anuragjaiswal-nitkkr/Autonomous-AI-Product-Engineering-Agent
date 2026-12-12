"""Hybrid RAG tests with the real (local, CPU) embedding and reranker models.

The models download from Hugging Face on the very first run, then load from the local cache.
"""

import sqlite3
from datetime import date
from pathlib import Path

import pytest

from backend.core.rag.dense_index import DenseIndex, Embedder
from backend.core.rag.documents import KnowledgeDoc, is_effective, load_docs, load_knowledge_dir, seed_knowledge
from backend.core.rag.fusion import reciprocal_rank_fusion
from backend.core.rag.retriever import HybridRetriever
from tests.stage2.conftest import KNOWLEDGE_DIR

TODAY = date(2026, 12, 13)
AFTER_V2 = date(2027, 2, 1)


def keys(results: list) -> list[str]:
    return [result.doc.doc_key for result in results]


def ids(results: list) -> list[str]:
    return [result.doc.id for result in results]


# ---------------------------------------------------------------- documents
def test_knowledge_dir_loads_with_unique_ids() -> None:
    docs = load_knowledge_dir(KNOWLEDGE_DIR)
    assert len(docs) == 22
    assert len({doc.id for doc in docs}) == len(docs)
    assert {"COMP-001@v1", "COMP-001@v2", "FIN-012@v1", "TKT-0142@v1", "BUG-0005@v1"} <= {doc.id for doc in docs}


def test_seed_knowledge_is_idempotent(conn: sqlite3.Connection) -> None:
    seed_knowledge(conn, KNOWLEDGE_DIR)
    seed_knowledge(conn, KNOWLEDGE_DIR)
    assert len(load_docs(conn)) == 22


def test_is_effective_versioning() -> None:
    docs = {doc.id: doc for doc in load_knowledge_dir(KNOWLEDGE_DIR)}
    v1, v2 = docs["COMP-001@v1"], docs["COMP-001@v2"]
    assert is_effective(v1, TODAY, docs) and not is_effective(v2, TODAY, docs)
    assert not is_effective(v1, AFTER_V2, docs) and is_effective(v2, AFTER_V2, docs)
    assert is_effective(v2, date(2027, 1, 1), docs)  # effective ON its effective date


def test_rrf_rewards_agreement() -> None:
    fused = reciprocal_rank_fusion([["a", "b", "c"], ["b", "c", "a"]], k=60)
    assert fused[0][0] == "b"                        # ranked 2nd and 1st beats 1st and 3rd
    assert fused[0][1] == pytest.approx(1 / 62 + 1 / 61)


# ---------------------------------------------------------------- retrieval
def test_calling_hours_query_finds_comp_001(retriever: HybridRetriever) -> None:
    results = retriever.search("agents cannot call customers after 7 PM", k=3, as_of=TODAY)
    assert "COMP-001" in keys(results)


def test_version_filter_before_2027_returns_v1(retriever: HybridRetriever) -> None:
    results = retriever.search("calling hours for recovery calls", k=5, as_of=TODAY)
    assert "COMP-001@v1" in ids(results) and "COMP-001@v2" not in ids(results)


def test_version_filter_after_2027_returns_v2(retriever: HybridRetriever) -> None:
    results = retriever.search("calling hours for recovery calls", k=5, as_of=AFTER_V2)
    assert "COMP-001@v2" in ids(results) and "COMP-001@v1" not in ids(results)


def test_superseded_versions_returned_when_asked(retriever: HybridRetriever) -> None:
    results = retriever.search("calling hours for recovery calls", k=5, as_of=AFTER_V2, include_superseded=True)
    by_id = {result.doc.id: result for result in results}
    assert by_id["COMP-001@v1"].is_effective is False
    assert by_id["COMP-001@v2"].is_effective is True
    assert not by_id["COMP-001@v1"].conflict  # history, not a conflict


def test_whatsapp_complaint_finds_open_ticket_and_past_bug(retriever: HybridRetriever) -> None:
    results = retriever.search("customers are not receiving WhatsApp payment reminders", k=5, as_of=TODAY)
    assert {"TKT-0142", "BUG-0005"} <= set(keys(results))


@pytest.mark.parametrize("rerank", [False, True])
def test_reranker_flag_on_and_off(retriever: HybridRetriever, rerank: bool) -> None:
    results = retriever.search("agents cannot call customers after 7 PM", k=3, as_of=TODAY, rerank=rerank)
    assert "COMP-001" in keys(results)


@pytest.mark.parametrize("mode", ["bm25", "dense", "hybrid"])
def test_every_mode_returns_k_results(retriever: HybridRetriever, mode: str) -> None:
    assert len(retriever.search("settlement discount", k=4, as_of=TODAY, mode=mode)) >= 4


def test_declared_conflict_returns_both_sides(retriever: HybridRetriever) -> None:
    results = retriever.search("DIWALI50 campaign promised flat 50% off", k=1, as_of=TODAY)
    by_key = {result.doc.doc_key: result for result in results}
    assert {"CAMP-DIWALI50", "FIN-012"} <= set(by_key)  # partner added even though k=1
    assert by_key["CAMP-DIWALI50"].conflict and by_key["FIN-012"].conflict
    assert by_key["FIN-012"].conflicts_with == ["CAMP-DIWALI50@v1"]


def test_two_effective_versions_are_flagged(embedder: Embedder, tmp_path: Path) -> None:
    """Data error: two versions of the same policy both effective -> return both, flagged."""
    docs = [
        KnowledgeDoc(id="POL-9@v1", doc_key="POL-9", doc_type="policy", title="Refund window",
                     body="Refunds within 7 days.", version=1),
        KnowledgeDoc(id="POL-9@v2", doc_key="POL-9", doc_type="policy", title="Refund window",
                     body="Refunds within 30 days.", version=2),
        KnowledgeDoc(id="DOC-X@v1", doc_key="DOC-X", doc_type="product_doc", title="Unrelated",
                     body="Dialer pacing settings."),
    ]
    small = HybridRetriever(docs, embedder, DenseIndex.build_or_load(docs, embedder, tmp_path))
    results = small.search("refund window days", k=2, as_of=TODAY)
    assert set(ids(results)) == {"POL-9@v1", "POL-9@v2"}
    assert all(result.conflict for result in results)


def test_index_is_reused_and_rebuilt_when_stale(embedder: Embedder, tmp_path: Path) -> None:
    docs = load_knowledge_dir(KNOWLEDGE_DIR)[:5]
    assert DenseIndex.build_or_load(docs, embedder, tmp_path).rebuilt is True
    assert DenseIndex.build_or_load(docs, embedder, tmp_path).rebuilt is False   # loaded from disk
    changed = [*docs[:4], KnowledgeDoc(id="NEW@v1", doc_key="NEW", doc_type="feedback", title="t", body="b")]
    assert DenseIndex.build_or_load(changed, embedder, tmp_path).rebuilt is True  # stale -> rebuilt
