"""Optional cross-encoder reranker.

BM25 and FAISS look at the query and each document separately. A cross-encoder reads the
(query, document) PAIR together, which is more accurate but much slower, so it only re-scores
the top few candidates. Enabled with RERANKER_ENABLED=true; evals/rag_eval.py measures whether
the extra latency is worth it.
"""

from backend.core.rag.documents import KnowledgeDoc


class Reranker:
    def __init__(self, model_name: str) -> None:
        self.model_name = model_name
        self._model = None

    def score(self, query: str, docs: list[KnowledgeDoc]) -> list[float]:
        if not docs:
            return []
        if self._model is None:
            from sentence_transformers import CrossEncoder  # heavy import, done lazily
            self._model = CrossEncoder(self.model_name, device="cpu")
        scores = self._model.predict([(query, doc.search_text) for doc in docs], show_progress_bar=False)
        return [float(score) for score in scores]
