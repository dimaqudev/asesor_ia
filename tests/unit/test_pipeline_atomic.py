"""Index build (rag/ingestion/pipeline.py): atomic publish (KI-2), cost in the manifest, cached rebuilds (KI-1).

The OpenAI path is exercised end to end against a mocked API (`respx`), with a synthetic corpus, a temporary
artifacts folder and an embedded Qdrant in tmp_path: no network, no key, no corpus needed.
"""
from __future__ import annotations

import json
import zlib

import httpx
import numpy as np
import pytest
import respx

from common import emb_cache, embeddings
from common import settings as settings_mod
from common.embeddings import EmbeddingError
from rag.ingestion import pipeline
from rag.ingestion.parse import Line, ParsedDoc, Section

URL = "https://api.openai.com/v1/embeddings"
MODEL = "openai:text-embedding-3-small"
CFG = {"chunker": "fixed", "chunk_size": 200, "overlap": 0, "contextual_header": False, "embedding_model": MODEL}


def make_doc(doc_id: str, ticker: str | None, doc_type: str, n_paragraphs: int = 6) -> ParsedDoc:
    paras = [f"{doc_id} paragraph {i}: " + " ".join(f"word{i}_{j}" for j in range(30)) for i in range(n_paragraphs)]
    title = "Item 1A. Risk Factors" if doc_type == "10-K" else "Section"
    text = "\n".join([title, *paras])
    lines, pos = [], 0
    for t in text.split("\n"):
        lines.append(Line(pos, pos + len(t)))
        pos += len(t) + 1
    meta = {"doc_type": doc_type, "sha256": f"{zlib.crc32(doc_id.encode()):08x}" * 8, "title": doc_id,
            "period_end": "2026-01-01" if ticker else None, "url": f"https://example.com/{doc_id}"}
    if ticker:
        meta["ticker"] = ticker
    return ParsedDoc(doc_id, meta, text, lines, [Section(1, title, 0, len(text))])


DOCS = [make_doc("AAA_10-K_2026-01-01", "AAA", "10-K"), make_doc("POL_x", None, "internal_policy")]


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    """Temporary artifacts, fake key, synthetic corpus, small batches, no backoff sleeps."""
    key_file = tmp_path / "test.env"
    key_file.write_text("OPENAI_API_KEY=sk-test-not-a-real-key\n", encoding="utf-8")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("ASESORIA_ENV_FILE", str(key_file))
    settings_mod.get_settings.cache_clear()
    monkeypatch.setattr(pipeline, "INDEXES", tmp_path / "indexes")
    monkeypatch.setattr(pipeline, "QDRANT", tmp_path / "qdrant")
    monkeypatch.setattr(emb_cache, "DEFAULT_PATH", tmp_path / "emb_cache.sqlite")
    monkeypatch.setattr(pipeline, "load_all_parsed", lambda: list(DOCS))
    monkeypatch.setattr(embeddings, "OPENAI_BATCH", 4)
    monkeypatch.setattr(embeddings, "_sleep", lambda s: None)
    yield tmp_path
    settings_mod.get_settings.cache_clear()


def _reply(request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    data = [{"object": "embedding", "index": i,
             "embedding": np.random.default_rng(zlib.crc32(t.encode())).normal(size=8).tolist()}
            for i, t in enumerate(body["input"])]
    usage = {"prompt_tokens": 10 * len(data), "total_tokens": 10 * len(data)}
    return httpx.Response(200, json={"object": "list", "model": body["model"], "data": data, "usage": usage})


@pytest.fixture
def api():
    with respx.mock(assert_all_mocked=True, assert_all_called=False) as router:
        yield router.post(URL)


def _n_chunks() -> int:
    return sum(len(pipeline.chunk_document(d, CFG)) for d in DOCS)


def _collections(env) -> list[str]:
    from qdrant_client import QdrantClient
    if not (env / "qdrant").exists():
        return []
    client = QdrantClient(path=str(env / "qdrant"))
    try:
        return sorted(c.name for c in client.get_collections().collections)
    finally:
        client.close()


def _manifest(env, index_id: str) -> dict:
    return json.loads((env / "indexes" / index_id / "manifest.json").read_text(encoding="utf-8"))


def test_api_dying_mid_build_leaves_no_index_dir(env, api):
    calls = []

    def first_ok_then_down(request):
        calls.append(request)
        return _reply(request) if len(calls) == 1 else httpx.Response(503, json={"error": {"message": "down"}})

    api.side_effect = first_ok_then_down
    assert _n_chunks() > 2 * embeddings.OPENAI_BATCH      # the failure really is mid-build
    with pytest.raises(EmbeddingError):
        pipeline.build_index(CFG)
    assert list((env / "indexes").iterdir()) == []        # no index dir, no leftover temporary dir
    assert _collections(env) == []
    assert len(calls) == 1 + embeddings.MAX_ATTEMPTS        # batch 1 paid, batch 2 retried and gave up


def test_retry_after_failure_only_pays_for_the_missing_batches(env, api):
    state = {"down": True, "n": 0}

    def flaky(request):
        state["n"] += 1
        if state["down"] and state["n"] > 1:
            return httpx.Response(500, json={"error": {"message": "boom"}})
        return _reply(request)

    api.side_effect = flaky
    with pytest.raises(EmbeddingError):
        pipeline.build_index(CFG)
    state["down"] = False
    index_id = pipeline.build_index(CFG)
    m = _manifest(env, index_id)
    n_batches = -(-_n_chunks() // embeddings.OPENAI_BATCH)
    assert m["cache_hits"] == embeddings.OPENAI_BATCH       # the batch paid before the failure
    assert m["api_calls"] == n_batches - 1


def test_manifest_records_provider_tokens_cost_and_rebuild_hits_the_cache(env, api):
    api.side_effect = _reply
    n = _n_chunks()
    index_id = pipeline.build_index(CFG)
    m = _manifest(env, index_id)
    assert m["embedding_provider"] == "openai" and m["embedding_model"] == MODEL
    assert m["api_calls"] == -(-n // embeddings.OPENAI_BATCH) and m["cache_hits"] == 0
    assert m["tokens"] == 10 * n
    assert m["usd_estimate"] == round(10 * n * 0.02 / 1e6, 6)   # list price, rounded to micro-dollars
    assert m["n_chunks"] == n and m["dim"] == 8 and m["documents"] == [d.doc_id for d in DOCS]
    assert "sk-test" not in json.dumps(m)                   # KI-3: the key never reaches the manifest
    assert _collections(env) == [m["qdrant_collection"]]
    calls_after_first = api.call_count

    assert pipeline.build_index(CFG) == index_id              # same config -> reuse, nothing rebuilt
    assert api.call_count == calls_after_first

    assert pipeline.build_index(CFG, force=True) == index_id  # forced rebuild: 100% cache hits, 0 API calls
    m2 = _manifest(env, index_id)
    assert api.call_count == calls_after_first
    assert (m2["api_calls"], m2["cache_hits"], m2["tokens"]) == (0, n, 0)
    assert _collections(env) == [m2["qdrant_collection"]]   # the previous version's collection is retired
    assert m2["qdrant_collection"] != m["qdrant_collection"]
    assert [p.name for p in (env / "indexes").iterdir()] == [index_id]


def test_failed_forced_rebuild_keeps_the_previous_index(env, api, monkeypatch):
    api.side_effect = _reply
    index_id = pipeline.build_index(CFG)
    before = _manifest(env, index_id)
    real_write = pipeline._write_qdrant

    def write_then_crash(collection, chunks, vectors):
        real_write(collection, chunks, vectors)
        raise RuntimeError("disk full")

    monkeypatch.setattr(pipeline, "_write_qdrant", write_then_crash)
    with pytest.raises(RuntimeError, match="disk full"):
        pipeline.build_index(CFG, force=True)
    assert _manifest(env, index_id) == before
    assert _collections(env) == [before["qdrant_collection"]]   # the half-written new collection was dropped
    assert [p.name for p in (env / "indexes").iterdir()] == [index_id]


def test_exclude_docs_changes_the_corpus_and_the_id():
    full = pipeline.index_id_for(CFG, DOCS)
    cfg = {**CFG, "exclude_docs": ["POL_x"]}
    docs = pipeline.select_docs(cfg, DOCS)
    assert [d.doc_id for d in docs] == ["AAA_10-K_2026-01-01"]
    assert pipeline.index_id_for(cfg, docs) != full
    assert pipeline.ingestion_config({**cfg, "exclude_docs": ["b", "a"]})["exclude_docs"] == ["a", "b"]
    with pytest.raises(ValueError, match="NOPE"):
        pipeline.select_docs({**CFG, "exclude_docs": ["NOPE"]}, DOCS)
