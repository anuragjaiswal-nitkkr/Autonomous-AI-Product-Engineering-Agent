"""HybridRetriever: the one entry point the agent uses to search the knowledge base.

search() steps:
  1. Decide which versions are visible on `as_of` (only effective ones, unless include_superseded).
  2. Rank visible docs with BM25 and with FAISS.
  3. mode="hybrid": fuse both rankings with RRF (k=60). mode="bm25"/"dense": use one ranking.
  4. Optional: re-score the top candidates with the cross-encoder reranker.
  5. Take the top k, then flag conflicts among effective documents and make sure BOTH sides
     of every conflict are returned.
"""

import sqlite3
from dataclasses import dataclass, field
from datetime import date
from typing import Literal

from backend.core.config import Settings
from backend.core.rag.bm25_index import BM25Index
from backend.core.rag.dense_index import DenseIndex, Embedder
from backend.core.rag.documents import KnowledgeDoc, is_effective, load_docs, seed_knowledge
from backend.core.rag.fusion import reciprocal_rank_fusion
from backend.core.rag.reranker import Reranker

Mode = Literal["hybrid", "bm25", "dense"]


@dataclass(frozen=True)
class SearchResult:
    doc: KnowledgeDoc
    score: float
    is_effective: bool
    conflict: bool = False
    conflicts_with: list[str] = field(default_factory=list)  # ids of the other side(s)


class HybridRetriever:
    def __init__(
        self,
        docs: list[KnowledgeDoc],
        embedder: Embedder,
        dense: DenseIndex,
        reranker: Reranker | None = None,
        *,
        rrf_k: int = 60,
        rerank_candidates: int = 10,
        reranker_enabled: bool = False,
    ) -> None:
        self.docs = docs
        self.by_id = {doc.id: doc for doc in docs}
        self.embedder = embedder
        self.dense = dense
        self.bm25 = BM25Index(docs)
        self.reranker = reranker
        self.rrf_k = rrf_k
        self.rerank_candidates = rerank_candidates
        self.reranker_enabled = reranker_enabled
        # One-entry memo: category-aware retrieval runs ~6 searches for the SAME query, so the
        # query is embedded once instead of six times. (query text, full dense ranking)
        self._last_dense: tuple[str, list[tuple[str, float]]] | None = None

    @classmethod
    def from_settings(cls, conn: sqlite3.Connection, settings: Settings) -> "HybridRetriever":
        """Load docs from knowledge_docs (seeding from knowledge/ if empty) and build/load the indexes."""
        docs = load_docs(conn)
        if not docs:
            seed_knowledge(conn, settings.knowledge_dir)
            docs = load_docs(conn)
        embedder = Embedder(settings.embedding_model)
        dense = DenseIndex.build_or_load(docs, embedder, settings.rag_index_dir)
        return cls(docs, embedder, dense, Reranker(settings.reranker_model),
                   reranker_enabled=settings.reranker_enabled)

    def search(
        self,
        query: str,
        k: int = 5,
        *,
        as_of: date,
        mode: Mode = "hybrid",
        rerank: bool | None = None,
        include_superseded: bool = False,
        doc_types: tuple[str, ...] | None = None,
    ) -> list[SearchResult]:
        effective_ids = {doc.id for doc in self.docs if is_effective(doc, as_of, self.by_id)}
        visible = set(self.by_id) if include_superseded else effective_ids
        if doc_types is not None:
            visible = {doc_id for doc_id in visible if self.by_id[doc_id].doc_type in doc_types}

        if mode == "bm25":
            ranked = self._bm25_ranked(query, visible)
        elif mode == "dense":
            ranked = self._dense_ranked(query, visible)
        else:
            bm25_ids = [doc_id for doc_id, _ in self._bm25_ranked(query, visible)]
            dense_ids = [doc_id for doc_id, _ in self._dense_ranked(query, visible)]
            ranked = reciprocal_rank_fusion([bm25_ids, dense_ids], k=self.rrf_k)

        use_reranker = self.reranker_enabled if rerank is None else rerank
        if use_reranker:
            ranked = self._rerank(query, ranked)

        top = ranked[:k]
        return self._with_conflicts(top, effective_ids, visible)

    def retrieve_by_type(
        self, query: str, doc_types: tuple[str, ...], k: int = 3, *, as_of: date, rerank: bool | None = None,
    ) -> list[SearchResult]:
        """Category-aware retrieval: rank ONLY documents of the given types.

        Searching each category separately means a highly relevant policy cannot be pushed out
        of the top k by past bugs that merely share words with the query.
        """
        return self.search(query, k, as_of=as_of, doc_types=doc_types, rerank=rerank)

    # ---------------------------------------------------------------- helpers
    def _bm25_ranked(self, query: str, visible: set[str]) -> list[tuple[str, float]]:
        return [(doc_id, score) for doc_id, score in self.bm25.rank(query) if doc_id in visible]

    def _dense_ranked(self, query: str, visible: set[str]) -> list[tuple[str, float]]:
        if self._last_dense is None or self._last_dense[0] != query:
            self._last_dense = (query, self.dense.rank(query, self.embedder))
        return [(doc_id, score) for doc_id, score in self._last_dense[1] if doc_id in visible]

    def _rerank(self, query: str, ranked: list[tuple[str, float]]) -> list[tuple[str, float]]:
        if self.reranker is None:
            raise ValueError("reranking requested but no reranker is configured")
        candidates = [doc_id for doc_id, _ in ranked[: self.rerank_candidates]]
        scores = self.reranker.score(query, [self.by_id[doc_id] for doc_id in candidates])
        reranked = sorted(zip(candidates, scores), key=lambda pair: (-pair[1], pair[0]))
        return reranked + ranked[self.rerank_candidates:]

    def _conflict_partners(self, doc: KnowledgeDoc, effective_ids: set[str]) -> list[str]:
        """Other EFFECTIVE docs that contradict `doc`: same doc_key (two live versions) or declared conflicts."""
        if doc.id not in effective_ids:
            return []
        partners = []
        for other_id in sorted(effective_ids):
            other = self.by_id[other_id]
            if other.id == doc.id:
                continue
            same_key = other.doc_key == doc.doc_key
            declared = doc.conflicts_with == other.doc_key or other.conflicts_with == doc.doc_key
            if same_key or declared:
                partners.append(other.id)
        return partners

    def _with_conflicts(
        self, top: list[tuple[str, float]], effective_ids: set[str], visible: set[str]
    ) -> list[SearchResult]:
        results: list[SearchResult] = []
        returned = [doc_id for doc_id, _ in top]
        scores = dict(top)
        # Bring in the other side of any conflict, even if it did not rank in the top k
        # (only if it is visible, e.g. of a requested doc_type).
        for doc_id in list(returned):
            for partner in self._conflict_partners(self.by_id[doc_id], effective_ids):
                if partner not in returned and partner in visible:
                    returned.append(partner)
                    scores[partner] = 0.0
        for doc_id in returned:
            # Flag every effective conflict partner, even one outside this result list, so a
            # category-filtered search still says "FIN-012 conflicts with CAMP-DIWALI50".
            partners = self._conflict_partners(self.by_id[doc_id], effective_ids)
            results.append(SearchResult(
                doc=self.by_id[doc_id], score=scores[doc_id], is_effective=doc_id in effective_ids,
                conflict=bool(partners), conflicts_with=partners,
            ))
        return results
