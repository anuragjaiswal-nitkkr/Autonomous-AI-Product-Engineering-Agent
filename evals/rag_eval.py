"""Retrieval evaluation: is hybrid better than BM25 or FAISS alone, is the reranker worth its latency,
and does category-aware retrieval (what the Stage 3 engine uses) fix the ranking problems of flat search?

    .\\.venv\\Scripts\\python.exe -m evals.rag_eval

Two labelled query sets:
    core  16 queries that share words with their documents (as_of 2026-12-01)
    hard  10 queries: paraphrases without the document's keywords, both policy dates, multi-document answers
An expected item is a doc_key ("BUG-0007") or, when the version matters, a doc id ("COMP-001@v2").

Flat configurations rank all documents together:
    Recall@k = share of the expected documents found in the top k results
    MRR      = mean of 1 / (rank of the first expected document); 0 if none in the top 10
Category-aware ("typed_hybrid", optionally + reranker) retrieves the top 2 of EACH type group separately (policies, tickets, past
bugs, PRDs, product docs, feedback), exactly as backend/engine/knowledge.py does. The LLM sees every group, so:
    Recall@ctx = share of the expected documents found anywhere in the typed context
    Group MRR  = 1 / (rank of the first expected document inside its own type group)
Latency = average milliseconds per query (models loaded and warmed up first).
Results are written to evals/results/rag_eval.json.
"""

import json
import time
from dataclasses import dataclass
from datetime import date
from typing import Any

from backend.core.config import PROJECT_ROOT, Settings
from backend.core.rag.dense_index import DenseIndex, Embedder
from backend.core.rag.documents import load_knowledge_dir
from backend.core.rag.reranker import Reranker
from backend.core.rag.retriever import HybridRetriever, SearchResult
from backend.engine.knowledge import TYPE_GROUPS

RESULTS_PATH = PROJECT_ROOT / "evals" / "results" / "rag_eval.json"
BEFORE_V2 = date(2026, 12, 1)    # COMP-001 v1 in force
AFTER_V2 = date(2027, 2, 1)      # COMP-001 v2 in force (from 2027-01-01)
TYPED_K_PER_GROUP = 2


@dataclass(frozen=True)
class LabelledQuery:
    text: str
    expected: frozenset[str]
    as_of: date = BEFORE_V2


def q(text: str, *expected: str, as_of: date = BEFORE_V2) -> LabelledQuery:
    return LabelledQuery(text, frozenset(expected), as_of)


CORE_QUERIES: list[LabelledQuery] = [
    q("agents cannot call customers after 7 PM", "COMP-001"),
    q("customer asked for a call back at 8:30 in the evening but the dialer blocked it", "COMP-001"),
    q("customers are not getting WhatsApp messages any more", "TKT-0142", "BUG-0005"),
    q("collection dashboard total does not match the finance report", "DOC-DASHBOARD"),
    q("DIWALI50 customers are not getting the promised 50% discount", "CAMP-DIWALI50", "FIN-012"),
    q("what is the lowest amount we can accept to settle a loan", "FIN-012"),
    q("we need an option to download reports", "PRD-002"),
    q("ranking of collection agents by amount collected", "PRD-001"),
    q("dialer should dial more numbers when agents are idle", "PRD-003"),
    q("borrowers are being called again every couple of minutes", "BUG-0007"),
    q("Hindi names show as junk characters in text messages", "BUG-0012"),
    q("the same reminder was sent twice to a borrower", "BUG-0013"),
    q("searching a customer by mobile number is very slow", "BUG-0004"),
    q("bounced payments still show as successful", "BUG-0014"),
    q("how is the settlement amount calculated", "DOC-SETTLEMENTS"),
    q("payments made after midnight appear under the previous day", "BUG-0003"),
]

HARD_QUERIES: list[LabelledQuery] = [
    # the Stage 2 failure: after v2 the policy must still be found, not only dialer bugs
    q("agents cannot call customers after 7 PM", "COMP-001@v2", as_of=AFTER_V2),
    # same paraphrase, two dates -> two different policy versions
    q("can my team ring borrowers late in the evening if they ask us to?", "COMP-001@v2", as_of=AFTER_V2),
    q("can my team ring borrowers late in the evening if they ask us to?", "COMP-001@v1", as_of=BEFORE_V2),
    # paraphrases that avoid the document's own words
    q("agents keep phoning the same person again and again", "BUG-0007"),
    q("field staff get kicked out of the app while visiting customers", "BUG-0010"),
    q("is anything planned for sending numbers to managers automatically every week?", "PRD-002"),
    q("texts in the regional language look broken", "BUG-0012"),
    # multi-document answers
    q("money on the main screen is higher than what actually reached the bank", "DOC-DASHBOARD", "BUG-0014"),
    q("festival offer customers are angry they still have to pay more than half", "CAMP-DIWALI50", "FIN-012"),
    q("has anyone already complained that reminders on whatsapp are not coming?", "TKT-0142", "BUG-0005"),
]

QUERY_SETS: dict[str, list[LabelledQuery]] = {"core": CORE_QUERIES, "hard": HARD_QUERIES}

FLAT_CONFIGURATIONS: list[tuple[str, str, bool]] = [
    # (name, mode, rerank)
    ("bm25_only", "bm25", False),
    ("faiss_only", "dense", False),
    ("hybrid_rrf", "hybrid", False),
    ("hybrid_rrf_reranker", "hybrid", True),
]


def _matches(result: SearchResult, expected_item: str) -> bool:
    return result.doc.id == expected_item if "@" in expected_item else result.doc.doc_key == expected_item


def _first_rank(results: list[SearchResult], expected_item: str) -> int | None:
    return next((rank for rank, r in enumerate(results, start=1) if _matches(r, expected_item)), None)


def _recall(results: list[SearchResult], expected: frozenset[str]) -> float:
    return sum(_first_rank(results, item) is not None for item in expected) / len(expected)


def _reciprocal(ranks: list[int | None]) -> float:
    found = [rank for rank in ranks if rank is not None]
    return 1 / min(found) if found else 0.0


def evaluate_flat(retriever: HybridRetriever, queries: list[LabelledQuery], mode: str, rerank: bool) -> dict:
    recall3 = recall5 = reciprocal = latency = 0.0
    misses: list[str] = []
    for query in queries:
        started = time.perf_counter()
        results = retriever.search(query.text, k=10, as_of=query.as_of, mode=mode, rerank=rerank)
        latency += (time.perf_counter() - started) * 1000
        recall3 += _recall(results[:3], query.expected)
        recall5 += _recall(results[:5], query.expected)
        reciprocal += _reciprocal([_first_rank(results, item) for item in query.expected])
        if _recall(results[:3], query.expected) == 0:
            misses.append(f"{query.text} (as_of {query.as_of})")
    n = len(queries)
    return {"recall@3": round(recall3 / n, 3), "recall@5": round(recall5 / n, 3), "mrr": round(reciprocal / n, 3),
            "avg_latency_ms": round(latency / n, 1), "queries_with_no_hit_in_top3": misses}


def evaluate_typed(retriever: HybridRetriever, queries: list[LabelledQuery], rerank: bool) -> dict:
    recall_ctx = reciprocal = latency = context_size = 0.0
    misses: list[str] = []
    for query in queries:
        started = time.perf_counter()
        groups = [retriever.retrieve_by_type(query.text, types, TYPED_K_PER_GROUP, as_of=query.as_of, rerank=rerank)
                  for types in TYPE_GROUPS.values()]
        latency += (time.perf_counter() - started) * 1000
        context = [result for group in groups for result in group]
        context_size += len(context)
        recall_ctx += _recall(context, query.expected)
        # rank of each expected document inside its own group (only one group can contain it)
        ranks = [rank for item in query.expected for group in groups
                 if (rank := _first_rank(group, item)) is not None]
        reciprocal += _reciprocal(ranks)
        if _recall(context, query.expected) < 1:
            misses.append(f"{query.text} (as_of {query.as_of})")
    n = len(queries)
    return {"recall@ctx": round(recall_ctx / n, 3), "group_mrr": round(reciprocal / n, 3),
            "avg_context_docs": round(context_size / n, 1), "avg_latency_ms": round(latency / n, 1),
            "queries_missing_an_expected_doc": misses}


def evaluate(retriever: HybridRetriever) -> dict[str, Any]:
    report: dict[str, Any] = {"typed_k_per_group": TYPED_K_PER_GROUP, "sets": {}}
    for _, mode, rerank in FLAT_CONFIGURATIONS:
        retriever.search("warm up", k=10, as_of=BEFORE_V2, mode=mode, rerank=rerank)  # load models first
    for set_name, queries in QUERY_SETS.items():
        flat = {name: evaluate_flat(retriever, queries, mode, rerank) for name, mode, rerank in FLAT_CONFIGURATIONS}
        typed = {"typed_hybrid": evaluate_typed(retriever, queries, rerank=False),
                 "typed_hybrid_reranker": evaluate_typed(retriever, queries, rerank=True)}
        report["sets"][set_name] = {"queries": len(queries), "flat": flat, "typed": typed}
    report["seven_pm_policy_rank_after_v2"] = seven_pm_check(retriever)
    return report


def seven_pm_check(retriever: HybridRetriever) -> dict[str, int | None]:
    """The specific Stage 2 regression: where does COMP-001@v2 rank for the 7 PM complaint after 2027-01-01?"""
    text = "agents cannot call customers after 7 PM"
    flat = retriever.search(text, k=10, as_of=AFTER_V2)
    policies = retriever.retrieve_by_type(text, TYPE_GROUPS["policies"], TYPED_K_PER_GROUP, as_of=AFTER_V2)
    return {"flat_hybrid_rank": _first_rank(flat, "COMP-001@v2"),
            "typed_rank_in_policies_group": _first_rank(policies, "COMP-001@v2")}


def build_retriever(settings: Settings) -> HybridRetriever:
    docs = load_knowledge_dir(settings.knowledge_dir)
    embedder = Embedder(settings.embedding_model)
    dense = DenseIndex.build_or_load(docs, embedder, settings.rag_index_dir)
    return HybridRetriever(docs, embedder, dense, Reranker(settings.reranker_model))


def print_table(report: dict[str, Any]) -> None:
    for set_name, block in report["sets"].items():
        print(f"\n[{set_name}] {block['queries']} labelled queries")
        print(f"{'configuration':<22}{'Recall@3':>10}{'Recall@5':>10}{'MRR':>8}{'ms/query':>10}")
        for name, m in block["flat"].items():
            print(f"{name:<22}{m['recall@3']:>10.3f}{m['recall@5']:>10.3f}{m['mrr']:>8.3f}{m['avg_latency_ms']:>10.1f}")
        print(f"{'category-aware':<22}{'Recall@ctx':>12}{'group MRR':>11}{'docs':>7}{'ms/query':>10}")
        for name, t in block["typed"].items():
            print(f"{name:<22}{t['recall@ctx']:>12.3f}{t['group_mrr']:>11.3f}{t['avg_context_docs']:>7.1f}"
                  f"{t['avg_latency_ms']:>10.1f}")
    check = report["seven_pm_policy_rank_after_v2"]
    print(f"\n7 PM complaint, as_of {AFTER_V2}: COMP-001@v2 rank flat hybrid = {check['flat_hybrid_rank']}, "
          f"in typed policies group = {check['typed_rank_in_policies_group']}")


def main() -> None:
    report = evaluate(build_retriever(Settings()))
    RESULTS_PATH.parent.mkdir(parents=True, exist_ok=True)
    RESULTS_PATH.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print_table(report)
    print(f"\nSaved to {RESULTS_PATH.relative_to(PROJECT_ROOT)}")


if __name__ == "__main__":
    main()
