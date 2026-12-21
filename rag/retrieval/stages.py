"""Retrieval building blocks. Each returns a ranked list of (chunk_idx, score), best first."""
from __future__ import annotations

import logging
import re
import unicodedata
from functools import lru_cache

import numpy as np

from common.embeddings import Embedder
from rag.retrieval.index import IndexView

log = logging.getLogger(__name__)
Ranked = list[tuple[int, float]]
QUERY_CACHE = 1024   # query embeddings kept in memory: an agent often repeats a query within a conversation


# ---------------------------------------------------------------- dense (Qdrant)
class DenseStage:
    def __init__(self, index: IndexView):
        self.index = index
        self.embedder = Embedder(index.manifest["embedding_model"])
        # per instance, so it never outlives the model; failed calls raise and are not cached
        self.embed_query = lru_cache(maxsize=QUERY_CACHE)(lambda q: self.embedder.embed_queries([q])[0])

    def search(self, query: str, n: int, qfilter: dict | None = None) -> Ranked:
        from qdrant_client import models
        vec = self.embed_query(query)
        flt = None
        if qfilter:
            flt = models.Filter(must=[
                models.FieldCondition(key=k, match=models.MatchAny(any=v) if isinstance(v, list)
                                      else models.MatchValue(value=v)) for k, v in qfilter.items()])
        res = self.index.qdrant.query_points(self.index.collection, query=vec.tolist(), limit=n,
                                             query_filter=flt, with_payload=["idx"])
        return [(p.payload["idx"], float(p.score)) for p in res.points]


# ---------------------------------------------------------------- lexical (BM25)
STOP = set("""a al algo como con de del el ella en es esta este hay la las lo los mas me mi no o para pero por
que se sin sobre su sus te tu un una uno y ya cual cuales cuanto cuantos cuanta donde quien
the of and to in for on with is are was be by an or as at from that this which what how does do it its
their our we they about any""".split())


def tokenize(text: str) -> list[str]:
    text = unicodedata.normalize("NFKD", text.lower())
    text = "".join(c for c in text if not unicodedata.combining(c))
    return [t for t in re.findall(r"[a-z0-9][a-z0-9\-\.%$]*[a-z0-9%]|[a-z0-9]", text) if t not in STOP]


class LexicalStage:
    def __init__(self, index: IndexView):
        from rank_bm25 import BM25Okapi
        self.index = index
        self.bm25 = BM25Okapi([tokenize(c.embed_text) for c in index.chunks])

    def search(self, query: str, n: int, allowed: np.ndarray | None = None) -> Ranked:
        scores = self.bm25.get_scores(tokenize(query))
        if allowed is not None:
            scores = np.where(allowed, scores, -np.inf)
        top = np.argsort(-scores)[:n]
        return [(int(i), float(scores[i])) for i in top if np.isfinite(scores[i]) and scores[i] > 0]


# ---------------------------------------------------------------- fusion
def rrf(rankings: list[Ranked], weights: list[float], k: int = 60) -> Ranked:
    """Reciprocal Rank Fusion: uses ranks, not scores (scores of BM25 and cosine are not comparable)."""
    fused: dict[int, float] = {}
    for ranking, w in zip(rankings, weights, strict=True):
        for rank, (idx, _) in enumerate(ranking):
            fused[idx] = fused.get(idx, 0.0) + w / (k + rank + 1)
    return sorted(fused.items(), key=lambda x: -x[1])


# ---------------------------------------------------------------- rerank (cross-encoder)
@lru_cache(maxsize=2)
def _cross_encoder(name: str):
    from fastembed.rerank.cross_encoder import TextCrossEncoder
    return TextCrossEncoder(model_name=name)


class RerankStage:
    def __init__(self, index: IndexView, model: str, use_header: bool = True):
        self.index, self.model, self.use_header = index, model, use_header

    def rerank(self, query: str, ranked: Ranked) -> Ranked:
        docs = [(self.index.chunks[i].header + "\n" if self.use_header else "") + self.index.chunks[i].text
                for i, _ in ranked]
        scores = list(_cross_encoder(self.model).rerank(query, docs, batch_size=16))
        order = np.argsort(-np.array(scores))
        return [(ranked[j][0], float(scores[j])) for j in order]
