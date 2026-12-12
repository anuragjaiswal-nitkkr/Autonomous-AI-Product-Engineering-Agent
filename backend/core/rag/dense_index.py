"""Semantic search: sentence-transformer embeddings in a FAISS inner-product index.

Embeddings are L2-normalised, so inner product == cosine similarity.
The index is saved under runtime/ with a fingerprint of (model + documents); if the documents
change, the fingerprint changes and the index is rebuilt automatically.
"""

import hashlib
import json
from pathlib import Path

import faiss
import numpy as np

from backend.core.rag.documents import KnowledgeDoc


class Embedder:
    """Lazy wrapper: the model (~90 MB) is downloaded/loaded only on first use."""

    def __init__(self, model_name: str) -> None:
        self.model_name = model_name
        self._model = None

    def encode(self, texts: list[str]) -> np.ndarray:
        if self._model is None:
            from sentence_transformers import SentenceTransformer  # heavy import, done lazily
            self._model = SentenceTransformer(self.model_name, device="cpu")
        vectors = self._model.encode(texts, normalize_embeddings=True, convert_to_numpy=True,
                                     show_progress_bar=False)
        return np.asarray(vectors, dtype="float32")


def fingerprint(docs: list[KnowledgeDoc], model_name: str) -> str:
    material = json.dumps([model_name] + [[doc.id, doc.search_text] for doc in docs])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


class DenseIndex:
    def __init__(self, ids: list[str], index: faiss.Index, rebuilt: bool) -> None:
        self.ids = ids
        self.index = index
        self.rebuilt = rebuilt  # True if embeddings were (re)computed, False if loaded from disk

    @classmethod
    def build_or_load(cls, docs: list[KnowledgeDoc], embedder: Embedder, index_dir: Path) -> "DenseIndex":
        ids = [doc.id for doc in docs]
        current = fingerprint(docs, embedder.model_name)
        index_path = index_dir / "dense.faiss"
        meta_path = index_dir / "dense_meta.json"

        if index_path.exists() and meta_path.exists():
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            if meta.get("fingerprint") == current:
                index = faiss.deserialize_index(np.fromfile(index_path, dtype="uint8"))
                return cls(ids, index, rebuilt=False)

        vectors = embedder.encode([doc.search_text for doc in docs])
        index = faiss.IndexFlatIP(vectors.shape[1])
        index.add(vectors)

        index_dir.mkdir(parents=True, exist_ok=True)
        # serialize_index -> bytes we write with Python, which avoids C++ file-path issues on Windows
        faiss.serialize_index(index).tofile(index_path)
        meta_path.write_text(json.dumps({"fingerprint": current, "model": embedder.model_name,
                                         "documents": len(ids)}), encoding="utf-8")
        return cls(ids, index, rebuilt=True)

    def rank(self, query: str, embedder: Embedder) -> list[tuple[str, float]]:
        """All document ids with their cosine similarity to the query, best first."""
        query_vector = embedder.encode([query])
        scores, positions = self.index.search(query_vector, len(self.ids))
        return [(self.ids[pos], float(score)) for pos, score in zip(positions[0], scores[0]) if pos != -1]
