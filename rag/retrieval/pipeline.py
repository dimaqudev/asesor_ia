"""Retriever = configurable pipeline over an index version.

  query -> [filters] -> dense and/or lexical candidates -> [RRF fusion] -> [cross-encoder rerank] -> top_k

Most questions arrive in Spanish while most documents are in English. The dense stage is multilingual and gets the
original `query`; BM25 only matches words, so it gets `query_en` (the agent's English version) when there is one.

Every optional stage is off by default and degrades gracefully: if it fails, the previous ranking is kept and the
failure is recorded in the trace (an optimisation must never fail the user's turn). If the dense stage fails (e.g. the
embeddings API is down), BM25 takes over, built on first use.

Abstention: `abstain = confidence < tau`. τ is calibrated on dev for one index and one scoring setup, because cosine
scales differ between embedding models, so it is read from config/runtime.yaml and a missing τ is an error at load
time, never a default (RT-2). When the stage that produces the confidence failed, the score is on another scale: the
result is marked `degraded` and τ is not applied.
"""
from __future__ import annotations

import logging
import time
from dataclasses import asdict, dataclass, field

import numpy as np
import yaml

from common.paths import CONFIG
from rag.retrieval.index import IndexedChunk, IndexView
from rag.retrieval.query_filters import Filters, allowed_docs, apply_filters
from rag.retrieval.stages import DenseStage, LexicalStage, RerankStage, rrf

log = logging.getLogger(__name__)

CHUNK_ONLY_META = ("section_id", "section_kind")  # chunk metadata that says nothing about the document

RUNTIME_PATH = CONFIG / "runtime.yaml"
RUNTIME = object()                                # Retriever(tau=RUNTIME): read τ from runtime.yaml
CONFIDENCE_KEYS = ("dense", "rerank_model")       # config that decides which score is the confidence

DEFAULTS = {
    "top_k": 8, "candidates": 24, "dense": True, "lexical": False,
    "rrf_k": 60, "dense_weight": 1.0, "lexical_weight": 1.0,
    "rerank_model": None, "rerank_candidates": 30, "metadata_filter": False,
}


class MissingTau(RuntimeError):
    """config/runtime.yaml has no abstention threshold for this index and scoring setup."""


def load_runtime() -> dict:
    """The `retrieval` section of config/runtime.yaml: index_id, cfg, tau, tau_source."""
    if not RUNTIME_PATH.exists():
        raise MissingTau(f"{RUNTIME_PATH} does not exist; calibrate τ on dev and write it")
    return (yaml.safe_load(RUNTIME_PATH.read_text(encoding="utf-8")) or {}).get("retrieval") or {}


def runtime_tau(index_id: str, cfg: dict) -> float:
    """τ for this index, or MissingTau. `cfg` must score the way the calibrated config did."""
    rt = load_runtime()
    if rt.get("index_id") != index_id or not isinstance(rt.get("tau"), int | float):
        raise MissingTau(f"no τ for index {index_id} in {RUNTIME_PATH.name} (it covers {rt.get('index_id')}); "
                         "calibrate it on dev")
    calibrated = {**DEFAULTS, **(rt.get("cfg") or {})}
    differs = [k for k in CONFIDENCE_KEYS if calibrated[k] != cfg[k]]
    if differs:
        raise MissingTau(f"τ of index {index_id} was calibrated with a different {', '.join(differs)}")
    return float(rt["tau"])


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
    abstain: bool = False     # confidence below τ: answer "no tengo información suficiente"
    degraded: bool = False    # the stage that gives the confidence failed; hits are best effort, τ not applied

    @property
    def confidence(self) -> float:
        """Calibrated-ish signal for abstention: reranker score if reranked, else top dense cosine.
        (RRF scores are rank-based and carry no confidence information.)"""
        return self.trace.get("confidence", float("-inf"))


class Retriever:
    def __init__(self, index_id: str, cfg: dict | None = None, *, tau: float | None | object = RUNTIME):
        """`tau=None` disables abstention explicitly; only evaluation and calibration should do that."""
        self.cfg = {**DEFAULTS, **(cfg or {})}
        self.tau = runtime_tau(index_id, self.cfg) if tau is RUNTIME else tau
        self.index = IndexView(index_id)
        self.dense = DenseStage(self.index) if self.cfg["dense"] else None
        self.lexical = LexicalStage(self.index) if self.cfg["lexical"] else None
        self.lexical_fallback: LexicalStage | None = None   # built only if the dense stage ever fails
        self.reranker = RerankStage(self.index, self.cfg["rerank_model"]) if self.cfg["rerank_model"] else None
        self.doc_meta: dict[str, dict] = {}
        for c in self.index.chunks:
            self.doc_meta.setdefault(c.doc_id, {k: v for k, v in c.meta.items() if k not in CHUNK_ONLY_META})
        self._doc_of = np.array([c.doc_id for c in self.index.chunks])
        self._kind_of = np.array([c.meta.get("section_kind") or "" for c in self.index.chunks])

    @classmethod
    def from_runtime(cls) -> Retriever:
        """The adopted configuration: index, stages and τ all come from config/runtime.yaml."""
        rt = load_runtime()
        if not rt.get("index_id"):
            raise MissingTau(f"{RUNTIME_PATH.name} names no retrieval index")
        return cls(rt["index_id"], rt.get("cfg"))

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
            return RetrievalResult(query, [], trace, abstain=self.tau is not None)

        rankings, weights, degraded = [], [], False
        if self.dense:
            t = time.perf_counter()
            try:
                r = self.dense.search(query, n, conditions)
                rankings.append(r)
                trace["confidence"] = r[0][1] if r else float("-inf")
                weights.append(cfg["dense_weight"])
            except Exception as e:  # noqa: BLE001
                trace["errors"].append(f"dense: {e}")
                log.warning("dense stage failed, falling back to BM25: %s", e)
                degraded = True
            trace["stages"]["dense_ms"] = round((time.perf_counter() - t) * 1000, 1)
        if self.lexical or degraded:
            t = time.perf_counter()
            try:
                if self.lexical is None:
                    self.lexical_fallback = self.lexical_fallback or LexicalStage(self.index)
                r = (self.lexical or self.lexical_fallback).search(query_en or query, n, mask)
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
                degraded = True     # the confidence falls back to the cosine, which τ was not calibrated on
                log.warning("rerank failed, keeping fused order: %s", e)
            trace["stages"]["rerank_ms"] = round((time.perf_counter() - t) * 1000, 1)

        hits = [Hit(rank=i + 1, score=s, chunk=self.index.chunks[idx])
                for i, (idx, s) in enumerate(ranked[:cfg["top_k"]])]
        trace["candidates"] = [self.index.chunks[i].chunk_id for i, _ in ranked]  # incl. discarded ones
        trace["latency_ms"] = round((time.perf_counter() - t_all) * 1000, 1)
        result = RetrievalResult(query, hits, trace, degraded=degraded)
        result.abstain = self.tau is not None and not degraded and result.confidence < self.tau
        return result

    def close(self) -> None:
        self.index.close()
