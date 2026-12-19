"""Retriever = configurable pipeline over an index version.

  query -> [filters] -> dense and/or lexical candidates -> [RRF fusion] -> [cross-encoder rerank] -> top_k

Most questions arrive in Spanish while most documents are in English. The dense stage is multilingual and gets the
original `query`; BM25 only matches words, so it gets `query_en` (the agent's English version) when there is one.

Every optional stage is off by default and degrades gracefully: if it fails, the previous ranking is kept and the
failure is recorded in the trace (an optimisation must never fail the user's turn).
"""
from __future__ import annotations

import logging
import time
from dataclasses import asdict, dataclass, field

import numpy as np

from retrieval.index import IndexedChunk, IndexView
from retrieval.query_filters import Filters, allowed_docs, apply_filters
from retrieval.stages import DenseStage, LexicalStage, RerankStage, rrf

log = logging.getLogger(__name__)

CHUNK_ONLY_META = ("section_id", "section_kind")  # chunk metadata that says nothing about the document

DEFAULTS = {
    "top_k": 8, "candidates": 24, "dense": True, "lexical": False,
    "rrf_k": 60, "dense_weight": 1.0, "lexical_weight": 1.0,
    "rerank_model": None, "rerank_candidates": 30, "metadata_filter": False,
}


@dataclass
class Hit:
    rank: int
    score: float
    chunk: IndexedChunk


@dataclass
class RetrievalResult:
    query: str
    hits: list[Hit]
    trace: dict = field(default_factory=dict)

    @property
    def confidence(self) -> float:
        """Calibrated-ish signal for abstention: reranker score if reranked, else top dense cosine.
        (RRF scores are rank-based and carry no confidence information.)"""
        return self.trace.get("confidence", float("-inf"))


class Retriever:
    def __init__(self, index_id: str, cfg: dict | None = None):
        self.cfg = {**DEFAULTS, **(cfg or {})}
        self.index = IndexView(index_id)
        self.dense = DenseStage(self.index) if self.cfg["dense"] else None
        self.lexical = LexicalStage(self.index) if self.cfg["lexical"] else None
        self.reranker = RerankStage(self.index, self.cfg["rerank_model"]) if self.cfg["rerank_model"] else None
        self.doc_meta: dict[str, dict] = {}
        for c in self.index.chunks:
            self.doc_meta.setdefault(c.doc_id, {k: v for k, v in c.meta.items() if k not in CHUNK_ONLY_META})
        self._doc_of = np.array([c.doc_id for c in self.index.chunks])
        self._kind_of = np.array([c.meta.get("section_kind") or "" for c in self.index.chunks])

    def _filter(self, query: str, filters: Filters | None, trace: dict) -> tuple[dict | None, np.ndarray | None]:
        """Returns the same filter twice: as Qdrant conditions and as a mask over chunks. (None, None) = no filter."""
        kind = None
        if filters:
            allowed, kind = apply_filters(filters, self.doc_meta), filters.section_kind
            trace["filter"] = {"explicit": asdict(filters), "allowed_docs": allowed}
        elif self.cfg["metadata_filter"]:
            allowed, why = allowed_docs(query, self.doc_meta)
            trace["filter"] = {**why, "allowed_docs": allowed}
            if allowed is None:
                return None, None
        else:
            return None, None
        conditions, mask = {"doc_id": allowed}, np.isin(self._doc_of, allowed)
        if kind:
            conditions["section_kind"] = kind
            mask &= self._kind_of == kind
        return conditions, mask

    def search(self, query: str, query_en: str | None = None, filters: Filters | None = None) -> RetrievalResult:
        cfg, trace = self.cfg, {"stages": {}, "errors": []}
        t_all = time.perf_counter()
        n = max(cfg["candidates"], cfg["rerank_candidates"] if self.reranker else 0, cfg["top_k"])

        conditions, mask = self._filter(query, filters, trace)
        if mask is not None and not mask.any():     # everything excluded: an empty answer, not an unfiltered one
            trace |= {"candidates": [], "latency_ms": round((time.perf_counter() - t_all) * 1000, 1)}
            return RetrievalResult(query, [], trace)

        rankings, weights = [], []
        if self.dense:
            t = time.perf_counter()
            try:
                r = self.dense.search(query, n, conditions)
                rankings.append(r)
                trace["confidence"] = r[0][1] if r else float("-inf")
                weights.append(cfg["dense_weight"])
            except Exception as e:  # noqa: BLE001
                trace["errors"].append(f"dense: {e}")
            trace["stages"]["dense_ms"] = round((time.perf_counter() - t) * 1000, 1)
        if self.lexical:
            t = time.perf_counter()
            try:
                r = self.lexical.search(query_en or query, n, mask)
                rankings.append(r)
                trace.setdefault("confidence", r[0][1] if r else float("-inf"))
                weights.append(cfg["lexical_weight"])
            except Exception as e:  # noqa: BLE001
                trace["errors"].append(f"lexical: {e}")
            trace["stages"]["lexical_ms"] = round((time.perf_counter() - t) * 1000, 1)

        ranked = rankings[0] if len(rankings) == 1 else rrf(rankings, weights, cfg["rrf_k"]) if rankings else []
        ranked = ranked[:n]

        if self.reranker and ranked:
            t = time.perf_counter()
            try:
                ranked = self.reranker.rerank(query, ranked[:cfg["rerank_candidates"]])
                trace["confidence"] = ranked[0][1]
            except Exception as e:  # noqa: BLE001
                trace["errors"].append(f"rerank: {e}")
                log.warning("rerank failed, keeping fused order: %s", e)
            trace["stages"]["rerank_ms"] = round((time.perf_counter() - t) * 1000, 1)

        hits = [Hit(rank=i + 1, score=s, chunk=self.index.chunks[idx])
                for i, (idx, s) in enumerate(ranked[:cfg["top_k"]])]
        trace["candidates"] = [self.index.chunks[i].chunk_id for i, _ in ranked]  # incl. discarded ones
        trace["latency_ms"] = round((time.perf_counter() - t_all) * 1000, 1)
        return RetrievalResult(query, hits, trace)

    def close(self) -> None:
        self.index.close()
