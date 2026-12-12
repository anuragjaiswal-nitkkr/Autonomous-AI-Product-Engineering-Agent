"""Retrieval evaluation: is hybrid better than BM25 or FAISS alone, and is the reranker worth its latency?

    .\\.venv\\Scripts\\python.exe -m evals.rag_eval

For each labelled query we know which documents (by doc_key) SHOULD come back.
Metrics, averaged over all queries:
    Recall@k = share of the expected documents found in the top k results
    MRR      = mean of 1 / (rank of the first expected document); 0 if none in the top 10
    Latency  = average milliseconds per query (models loaded and warmed up first)
Results are written to evals/results/rag_eval.json.
"""

import json
import time
from datetime import date
from pathlib import Path
from typing import Any

from backend.core.config import PROJECT_ROOT, Settings
from backend.core.rag.dense_index import DenseIndex, Embedder
from backend.core.rag.documents import load_knowledge_dir
from backend.core.rag.reranker import Reranker
from backend.core.rag.retriever import HybridRetriever

EVAL_AS_OF = date(2026, 12, 1)
RESULTS_PATH = PROJECT_ROOT / "evals" / "results" / "rag_eval.json"

# (query as a user would type it, expected doc_keys)
LABELLED_QUERIES: list[tuple[str, set[str]]] = [
    ("agents cannot call customers after 7 PM", {"COMP-001"}),
    ("customer asked for a call back at 8:30 in the evening but the dialer blocked it", {"COMP-001"}),
    ("customers are not getting WhatsApp messages any more", {"TKT-0142", "BUG-0005"}),
    ("collection dashboard total does not match the finance report", {"DOC-DASHBOARD"}),
    ("DIWALI50 customers are not getting the promised 50% discount", {"CAMP-DIWALI50", "FIN-012"}),
    ("what is the lowest amount we can accept to settle a loan", {"FIN-012"}),
    ("we need an option to download reports", {"PRD-002"}),
    ("ranking of collection agents by amount collected", {"PRD-001"}),
    ("dialer should dial more numbers when agents are idle", {"PRD-003"}),
    ("borrowers are being called again every couple of minutes", {"BUG-0007"}),
    ("Hindi names show as junk characters in text messages", {"BUG-0012"}),
    ("the same reminder was sent twice to a borrower", {"BUG-0013"}),
    ("searching a customer by mobile number is very slow", {"BUG-0004"}),
    ("bounced payments still show as successful", {"BUG-0014"}),
    ("how is the settlement amount calculated", {"DOC-SETTLEMENTS"}),
    ("payments made after midnight appear under the previous day", {"BUG-0003"}),
]

CONFIGURATIONS: list[tuple[str, str, bool]] = [
    # (name, mode, rerank)
    ("bm25_only", "bm25", False),
    ("faiss_only", "dense", False),
    ("hybrid_rrf", "hybrid", False),
    ("hybrid_rrf_reranker", "hybrid", True),
]


def _ranked_keys(results: list) -> list[str]:
    """doc_keys in rank order, without duplicates (two versions of one policy count once)."""
    seen: list[str] = []
    for result in results:
        if result.doc.doc_key not in seen:
            seen.append(result.doc.doc_key)
    return seen


def evaluate(retriever: HybridRetriever) -> dict[str, Any]:
    report: dict[str, Any] = {"as_of": EVAL_AS_OF.isoformat(), "queries": len(LABELLED_QUERIES), "configs": {}}
    for name, mode, rerank in CONFIGURATIONS:
        retriever.search("warm up", k=10, as_of=EVAL_AS_OF, mode=mode, rerank=rerank)  # load models first
        recall3 = recall5 = reciprocal = latency = 0.0
        misses: list[str] = []
        for query, expected in LABELLED_QUERIES:
            started = time.perf_counter()
            results = retriever.search(query, k=10, as_of=EVAL_AS_OF, mode=mode, rerank=rerank)
            latency += (time.perf_counter() - started) * 1000
            ranked = _ranked_keys(results)[:10]
            recall3 += len(expected & set(ranked[:3])) / len(expected)
            recall5 += len(expected & set(ranked[:5])) / len(expected)
            first_hit = next((rank for rank, key in enumerate(ranked, start=1) if key in expected), None)
            reciprocal += 1 / first_hit if first_hit else 0.0
            if not expected & set(ranked[:3]):
                misses.append(query)
        n = len(LABELLED_QUERIES)
        report["configs"][name] = {
            "recall@3": round(recall3 / n, 3),
            "recall@5": round(recall5 / n, 3),
            "mrr": round(reciprocal / n, 3),
            "avg_latency_ms": round(latency / n, 1),
            "queries_with_no_hit_in_top3": misses,
        }
    return report


def build_retriever(settings: Settings) -> HybridRetriever:
    docs = load_knowledge_dir(settings.knowledge_dir)
    embedder = Embedder(settings.embedding_model)
    dense = DenseIndex.build_or_load(docs, embedder, settings.rag_index_dir)
    return HybridRetriever(docs, embedder, dense, Reranker(settings.reranker_model))


def print_table(report: dict[str, Any]) -> None:
    print(f"RAG evaluation: {report['queries']} labelled queries, as_of {report['as_of']}")
    print(f"{'configuration':<22}{'Recall@3':>10}{'Recall@5':>10}{'MRR':>8}{'ms/query':>10}")
    for name, metrics in report["configs"].items():
        print(f"{name:<22}{metrics['recall@3']:>10.3f}{metrics['recall@5']:>10.3f}"
              f"{metrics['mrr']:>8.3f}{metrics['avg_latency_ms']:>10.1f}")


def main() -> None:
    report = evaluate(build_retriever(Settings()))
    RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    RESULTS_PATH.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print_table(report)
    print(f"\nSaved to {RESULTS_PATH.relative_to(PROJECT_ROOT)}")


if __name__ == "__main__":
    main()
