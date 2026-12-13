"""Category-aware retrieval for the engine.

Instead of one mixed top-k list, the engine searches each category separately (policies, open
tickets, past bugs, PRDs, product docs, feedback) and gives the LLM labelled groups. A relevant
policy can then never be pushed out of the context by past bugs that happen to share words.
"""

import sqlite3
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from backend.core.config import Settings
from backend.core.rag.dense_index import DenseIndex, Embedder
from backend.core.rag.documents import KnowledgeDoc, load_docs, save_docs, seed_knowledge
from backend.core.rag.reranker import Reranker
from backend.core.rag.retriever import HybridRetriever, SearchResult

# group name -> doc types searched for that group (order = order shown to the LLM)
TYPE_GROUPS: dict[str, tuple[str, ...]] = {
    "policies": ("policy",),
    "open_tickets": ("ticket",),
    "past_bugs": ("past_bug",),
    "prds": ("prd",),
    "product_docs": ("product_doc",),
    "feedback": ("feedback",),
}


@dataclass
class TypedContext:
    groups: dict[str, list[SearchResult]] = field(default_factory=dict)

    def all_results(self) -> list[SearchResult]:
        return [result for results in self.groups.values() for result in results]

    def doc_ids(self) -> list[str]:
        """Both forms are valid citations: 'COMP-001' and 'COMP-001@v2'."""
        ids: list[str] = []
        for result in self.all_results():
            ids += [result.doc.doc_key, result.doc.id]
        return ids

    def open_ticket_keys(self) -> set[str]:
        return {r.doc.doc_key for r in self.groups.get("open_tickets", []) if r.doc.status == "open"}

    def evidence_texts(self) -> list[str]:
        return [f"{r.doc.title}\n{r.doc.body}" for r in self.all_results()]

    def as_prompt_text(self, body_chars: int = 450) -> str:
        sections = []
        for group, results in self.groups.items():
            lines = [f"### {group.upper()}"]
            if not results:
                lines.append("(none)")
            for r in results:
                meta = [f"id {r.doc.id}"]
                if r.doc.status:
                    meta.append(f"status {r.doc.status}")
                if r.doc.effective_date:
                    meta.append(f"effective from {r.doc.effective_date}")
                if r.conflict:
                    meta.append(f"CONFLICTS WITH {', '.join(r.conflicts_with)}")
                body = r.doc.body if len(r.doc.body) <= body_chars else r.doc.body[:body_chars] + "..."
                lines.append(f"- [doc:{r.doc.doc_key}] {r.doc.title} ({'; '.join(meta)})\n  {body}")
            sections.append("\n".join(lines))
        return "\n\n".join(sections)


class KnowledgeBase:
    """Owns the retriever and rebuilds it when knowledge_docs changes (e.g. new feedback)."""

    def __init__(
        self,
        conn: sqlite3.Connection,
        embedder: Embedder,
        index_dir: Path,
        reranker: Reranker | None = None,
        reranker_enabled: bool = False,
        k_per_group: int = 2,
    ) -> None:
        self.conn = conn
        self.embedder = embedder
        self.index_dir = index_dir
        self.reranker = reranker
        self.reranker_enabled = reranker_enabled
        self.k_per_group = k_per_group
        self.retriever: HybridRetriever
        self.reload()

    @classmethod
    def from_settings(cls, conn: sqlite3.Connection, settings: Settings) -> "KnowledgeBase":
        return cls(conn, Embedder(settings.embedding_model), settings.rag_index_dir,
                   Reranker(settings.reranker_model), settings.reranker_enabled)

    def reload(self, knowledge_dir: Path | None = None) -> None:
        docs = load_docs(self.conn)
        if not docs and knowledge_dir is not None:
            seed_knowledge(self.conn, knowledge_dir)
            docs = load_docs(self.conn)
        if not docs:
            raise RuntimeError("knowledge_docs is empty: seed the knowledge base first")
        dense = DenseIndex.build_or_load(docs, self.embedder, self.index_dir)
        self.retriever = HybridRetriever(docs, self.embedder, dense, self.reranker,
                                         reranker_enabled=self.reranker_enabled)

    def add_document(self, doc: KnowledgeDoc) -> None:
        save_docs(self.conn, [doc])
        self.reload()

    def retrieve(self, query: str, as_of: date) -> TypedContext:
        context = TypedContext()
        for group, doc_types in TYPE_GROUPS.items():
            results = self.retriever.retrieve_by_type(query, doc_types, self.k_per_group, as_of=as_of)
            if group == "open_tickets":
                results = [r for r in results if r.doc.status == "open"]
            context.groups[group] = results
        return context
