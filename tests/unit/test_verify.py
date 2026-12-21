"""rag/evaluation/verify.py: a clean index passes every check; each kind of corruption fails its own check (exit 1).

Uses a tiny synthetic index built by the real pipeline with a fake embedder, in tmp_path (no corpus, no model).
"""
from __future__ import annotations

import json
import sys
import zlib

import numpy as np
import pytest

from rag.evaluation import verify
from rag.ingestion import pipeline
from rag.ingestion.parse import Line, ParsedDoc, Section


def make_doc(doc_id: str, ticker: str | None, doc_type: str, n_paragraphs: int = 6) -> ParsedDoc:
    paras = [f"{doc_id} paragraph {i}: " + " ".join(f"word{i}_{j}" for j in range(30)) for i in range(n_paragraphs)]
    text = "\n".join(["Item 1A. Risk Factors", *paras])
    lines, pos = [], 0
    for t in text.split("\n"):
        lines.append(Line(pos, pos + len(t)))
        pos += len(t) + 1
    meta = {"doc_type": doc_type, "sha256": f"{zlib.crc32(doc_id.encode()):08x}" * 8, "title": doc_id,
            "period_end": "2026-01-01" if ticker else None}
    if ticker:
        meta["ticker"] = ticker
    return ParsedDoc(doc_id, meta, text, lines, [Section(1, "Item 1A. Risk Factors", 0, len(text))])


DOCS = [make_doc("AAA_10-K_2026-01-01", "AAA", "10-K"), make_doc("POL_x", None, "internal_policy")]

CFG = {"chunker": "fixed", "chunk_size": 200, "overlap": 0, "embedding_model": "fake-model"}


def _fake_embed(model_name, texts):
    rng = np.random.default_rng(0)
    v = rng.normal(size=(len(texts), 6)).astype(np.float32)
    v /= np.linalg.norm(v, axis=1, keepdims=True)
    return v, {"provider": "local", "model": model_name, "dims": 6, "tokens": 0, "api_calls": 0, "cache_hits": 0,
               "usd_estimate": 0.0}


@pytest.fixture
def index(tmp_path, monkeypatch):
    for mod in (pipeline, verify):
        monkeypatch.setattr(mod, "INDEXES", tmp_path / "indexes")
        monkeypatch.setattr(mod, "QDRANT", tmp_path / "qdrant")
    monkeypatch.setattr(pipeline, "load_all_parsed", lambda: list(DOCS))
    monkeypatch.setattr(pipeline, "_embed", _fake_embed)
    by_id = {d.doc_id: d for d in DOCS}
    monkeypatch.setattr(verify, "load_parsed", lambda doc_id: by_id[doc_id])
    index_id = pipeline.build_index(CFG)
    return index_id, tmp_path / "indexes" / index_id


def _failed(report: dict) -> set[str]:
    return {c["check"] for c in report["checks"] if not c["ok"]}


def _rewrite_chunks(path, fn):
    rows = [json.loads(line) for line in (path / "chunks.jsonl").read_text(encoding="utf-8").splitlines()]
    rows = fn(rows)
    (path / "chunks.jsonl").write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def test_clean_index_passes_and_writes_report(index, monkeypatch, capsys):
    index_id, path = index
    monkeypatch.setattr(sys, "argv", ["verify", index_id])
    assert verify.main() == 0
    report = json.loads((path / "verify.json").read_text(encoding="utf-8"))
    assert report["ok"] and _failed(report) == set()
    assert [c["check"] for c in report["checks"]] == ["counts", "offsets", "coverage", "vectors", "filing_metadata"]
    assert "all checks passed" in capsys.readouterr().out


def test_shifted_offsets_fail(index):
    index_id, path = index

    def shift(rows):
        rows[3]["start"] += 1
        return rows

    _rewrite_chunks(path, shift)
    report = verify.verify(index_id)
    assert _failed(report) == {"offsets"}
    assert next(c for c in report["checks"] if c["check"] == "offsets")["mismatches"] == 1


def test_missing_document_chunks_fail_coverage_and_counts(index, monkeypatch):
    index_id, path = index
    _rewrite_chunks(path, lambda rows: [r for r in rows if r["doc_id"] != "POL_x"])
    monkeypatch.setattr(sys, "argv", ["verify", index_id])
    assert verify.main() == 1
    report = json.loads((path / "verify.json").read_text(encoding="utf-8"))
    assert _failed(report) == {"coverage", "counts"}


def test_unnormalised_or_nan_vectors_fail(index):
    index_id, path = index
    v = np.load(path / "vectors.npy")
    v[0] *= 2
    v[1, 0] = np.nan
    np.save(path / "vectors.npy", v)
    report = verify.verify(index_id)
    assert _failed(report) == {"vectors"}
    vec = next(c for c in report["checks"] if c["check"] == "vectors")
    assert vec["finite"] is False


def test_filing_chunk_without_period_fails(index):
    index_id, path = index

    def drop_period(rows):
        next(r for r in rows if r["meta"]["doc_type"] == "10-K")["meta"]["period_end"] = None
        return rows

    _rewrite_chunks(path, drop_period)
    assert _failed(verify.verify(index_id)) == {"filing_metadata"}


def test_missing_qdrant_collection_fails(index):
    index_id, path = index
    pipeline._drop_collection(json.loads((path / "manifest.json").read_text(encoding="utf-8"))["qdrant_collection"])
    report = verify.verify(index_id)
    assert not report["ok"] and report["qdrant_error"]
    assert {"counts", "vectors"} <= _failed(report)
