"""Abstention by calibrated τ, BM25 fallback when the dense stage fails, and the query-embedding cache."""
from __future__ import annotations

import json

import pytest
import yaml
from test_retrieval_filters import build_toy_index

from common.paths import EXPERIMENTS
from rag.retrieval import pipeline, stages
from rag.retrieval.fragments import DEGRADED_NOTICE, to_fragments
from rag.retrieval.pipeline import MissingTau, Retriever
from rag.retrieval.query_filters import Filters

Q = "supply chain currency risk"


@pytest.fixture
def env(tmp_path, monkeypatch):
    """(index_id, open(**kw), write_runtime(dict)); closes every retriever it opened."""
    index_id = build_toy_index(tmp_path, monkeypatch)
    runtime = tmp_path / "runtime.yaml"
    monkeypatch.setattr(pipeline, "RUNTIME_PATH", runtime)
    opened = []

    def open_(cfg=None, **kw):
        opened.append(Retriever(index_id, cfg, **kw))
        return opened[-1]

    yield index_id, open_, lambda d: runtime.write_text(yaml.safe_dump({"retrieval": d}), encoding="utf-8")
    for r in opened:
        r.close()


def _break(monkeypatch, retriever):
    def down(texts):
        raise RuntimeError("embeddings API down")
    monkeypatch.setattr(retriever.dense.embedder, "embed_queries", down)


# ------------------------------------------------------------------ τ
def test_missing_tau_fails_at_load(env):
    index_id, open_, write = env
    with pytest.raises(MissingTau, match="does not exist"):
        open_()
    write({"index_id": "idx_other", "tau": 0.5})
    with pytest.raises(MissingTau, match=index_id):
        open_()
    write({"index_id": index_id})
    with pytest.raises(MissingTau, match="no τ"):
        open_()
    with pytest.raises(MissingTau):
        Retriever.from_runtime()


def test_tau_calibrated_on_another_confidence_scale_is_rejected(env):
    index_id, open_, write = env
    write({"index_id": index_id, "tau": 0.5, "cfg": {"rerank_model": "some-cross-encoder"}})
    with pytest.raises(MissingTau, match="rerank_model"):
        open_({"rerank_model": None})


def test_abstains_below_tau_only(env):
    index_id, open_, write = env
    write({"index_id": index_id, "tau": 0.5, "cfg": {"top_k": 3}})
    r = Retriever.from_runtime()
    try:
        assert r.tau == 0.5 and r.cfg["top_k"] == 3
        good = r.search(Q)
        assert good.confidence >= 0.5 and not good.abstain and len(good.hits) == 3
        bad = r.search("ceviche limón cebolla")
        assert bad.confidence < 0.5 and bad.abstain
        r.tau = good.confidence                     # boundary: abstain is strictly below τ
        assert not r.search(Q).abstain
        nothing = r.search(Q, filters=Filters(section_kind="nope"))
        assert nothing.hits == [] and nothing.abstain and not nothing.degraded
    finally:
        r.close()


def test_tau_none_never_abstains(env):
    _, open_, _ = env
    assert not open_(tau=None).search("ceviche limón cebolla").abstain


# ------------------------------------------------------------------ degradation
def test_dense_failure_falls_back_to_bm25_without_abstaining(env, monkeypatch):
    _, open_, _ = env
    r = open_(tau=1e9)                              # would always abstain if τ were applied
    assert r.search(Q).abstain and r.lexical_fallback is None      # BM25 is not built while dense works
    _break(monkeypatch, r)
    seen = []
    real = stages.LexicalStage.search
    monkeypatch.setattr(stages.LexicalStage, "search", lambda self, q, n, m: seen.append(q) or real(self, q, n, m))
    res = r.search("cadena de suministro", query_en=Q, filters=Filters(ticker="AAPL"))
    assert res.hits and res.degraded and not res.abstain
    assert res.trace["errors"] == ["dense: embeddings API down"]
    assert seen == [Q]
    assert "MSFT_2026" not in {h.chunk.doc_id for h in res.hits}   # filters still hold
    assert {f.notice for f in to_fragments(res)} == {DEGRADED_NOTICE}
    built = r.lexical_fallback
    r.search(Q)
    assert r.lexical_fallback is built              # built once


def test_recovers_after_the_outage(env, monkeypatch):
    _, open_, _ = env
    r = open_(tau=None)
    with monkeypatch.context() as m:
        _break(m, r)
        assert r.search(Q).degraded
    res = r.search(Q)                               # the failure was not cached
    assert not res.degraded and res.trace["errors"] == []
    assert {f.notice for f in to_fragments(res)} == {None}


def test_every_stage_failing_still_returns_a_result(env, monkeypatch):
    _, open_, _ = env
    r = open_(tau=0.5)
    _break(monkeypatch, r)

    def broken(self, *a):
        raise RuntimeError("no bm25")
    monkeypatch.setattr(stages.LexicalStage, "search", broken)
    res = r.search(Q)
    assert res.hits == [] and res.degraded and not res.abstain
    assert res.trace["errors"] == ["dense: embeddings API down", "lexical: no bm25"]


def test_rerank_failure_keeps_the_order_and_does_not_apply_tau(env, monkeypatch):
    _, open_, _ = env
    r = open_({"rerank_model": "x"}, tau=1e9)

    def broken(*a):
        raise RuntimeError("no model")
    monkeypatch.setattr(r.reranker, "rerank", broken)
    res = r.search(Q)
    assert res.trace["errors"] == ["rerank: no model"] and res.degraded and not res.abstain
    assert [h.chunk.chunk_id for h in res.hits] == [h.chunk.chunk_id for h in _hits_without_rerank(r)]


def _hits_without_rerank(r):
    reranker, r.reranker = r.reranker, None
    try:
        return r.search(Q).hits
    finally:
        r.reranker = reranker


# ------------------------------------------------------------------ query cache
def test_repeated_queries_are_embedded_once(env):
    _, open_, _ = env
    r = open_(tau=None)
    first, second = r.search(Q), r.search(Q)
    r.search("another query")
    assert r.dense.embedder.queries == [Q, "another query"]
    assert [h.score for h in first.hits] == [h.score for h in second.hits]
    assert r.dense.embed_query.cache_info().maxsize == 1024


# ------------------------------------------------------------------ the versioned config/runtime.yaml
def test_versioned_runtime_matches_the_experiment_it_cites():
    rt = pipeline.load_runtime()
    exp = EXPERIMENTS / "EXP-007_corpus-v2"
    metrics = json.loads((exp / "results" / "dev" / "metrics.json").read_text(encoding="utf-8"))
    assert rt["index_id"] == metrics["index_id"]
    assert rt["cfg"] == yaml.safe_load((exp / "config.yaml").read_text(encoding="utf-8"))["retrieval"]
    assert 0 <= metrics["abstention"]["threshold"] - rt["tau"] < 1e-4     # rounded down, never up
    assert rt["provisional"] is False
    assert pipeline.runtime_tau(rt["index_id"], {**pipeline.DEFAULTS, **rt["cfg"]}) == rt["tau"]
