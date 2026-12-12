"""Reciprocal Rank Fusion (RRF): merge several rankings using ranks only, not raw scores.

    rrf_score(doc) = sum over rankings of 1 / (k + rank_of_doc_in_that_ranking)   (rank starts at 1)

Why ranks: BM25 scores (0..~15) and cosine scores (-1..1) are on different scales, so adding
them would be meaningless. k=60 (from the original RRF paper) damps the advantage of rank 1
over rank 2, so a document ranked well by BOTH retrievers wins.
"""


def reciprocal_rank_fusion(rankings: list[list[str]], k: int = 60) -> list[tuple[str, float]]:
    scores: dict[str, float] = {}
    for ranking in rankings:
        for rank, doc_id in enumerate(ranking, start=1):
            scores[doc_id] = scores.get(doc_id, 0.0) + 1.0 / (k + rank)
    # sort by score, then by id so ties are deterministic
    return sorted(scores.items(), key=lambda pair: (-pair[1], pair[0]))
