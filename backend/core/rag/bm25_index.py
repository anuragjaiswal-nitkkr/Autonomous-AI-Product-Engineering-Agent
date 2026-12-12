"""Keyword search with BM25 (rank_bm25). Good at exact words: codes, error names, "7 PM"."""

import re

from rank_bm25 import BM25Okapi

from backend.core.rag.documents import KnowledgeDoc

STOPWORDS: frozenset[str] = frozenset(
    "a an and are as at be but by can do does for from has have how i in is it its not of on or our "
    "so that the their them they this to was we were what when which who why will with you your".split()
)


def tokenize(text: str) -> list[str]:
    """Lower-case words and numbers, minus stop-words, with a crude plural strip (calls -> call)."""
    tokens = []
    for word in re.findall(r"[a-z0-9_]+", text.lower()):
        if word in STOPWORDS:
            continue
        if len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
            word = word[:-1]
        tokens.append(word)
    return tokens


class BM25Index:
    """Built in memory from the documents. Cheap (milliseconds), so it is never persisted."""

    def __init__(self, docs: list[KnowledgeDoc]) -> None:
        self.ids = [doc.id for doc in docs]
        self._bm25 = BM25Okapi([tokenize(doc.search_text) for doc in docs])

    def rank(self, query: str) -> list[tuple[str, float]]:
        """All document ids with their BM25 score, best first."""
        scores = self._bm25.get_scores(tokenize(query))
        ranked = sorted(zip(self.ids, scores), key=lambda pair: pair[1], reverse=True)
        return [(doc_id, float(score)) for doc_id, score in ranked]
