"""Filters and query routing in the retriever, on a toy index built by the real pipeline.

Only the embedding model is faked (hashed bag of words, so a query is close to chunks sharing its words); chunking,
Qdrant filtering and BM25 are the production code. `build_toy_index` is reused by test_retrieval_resilience.
"""
from __future__ import annotations

import re
import zlib

import numpy as np
import pytest

from rag.ingestion import pipeline as ingestion_pipeline
from rag.ingestion.parse import Line, ParsedDoc, Section
from rag.retrieval import index as index_mod
from rag.retrieval import stages
from rag.retrieval.pipeline import Retriever
from rag.retrieval.query_filters import Filters, allowed_docs, apply_filters

BODY = "Supply chain disruption and currency risk could reduce revenue and margins. " * 12
CFG = {"chunker": "section", "chunk_size": 400, "overlap": 0, "min_section_chars": 30, "embedding_model": "toy"}
BOTH = {"dense": True, "lexical": True, "top_k": 50, "candidates": 50}


def _embed(texts: list[str]) -> np.ndarray:
    out = np.zeros((len(texts), 64), dtype=np.float32)
    for i, t in enumerate(texts):
        for w in re.findall(r"\w+", t.lower()):
            out[i, zlib.crc32(w.encode()) % 64] += 1
    return out / np.clip(np.linalg.norm(out, axis=1, keepdims=True), 1e-9, None)


class ToyEmbedder:
    def __init__(self, model_name: str):
        self.queries: list[str] = []

    def embed_queries(self, texts):
        self.queries += texts
        return _embed(texts)


def _doc(doc_id: str, ticker: str | None, doc_type: str, period: str | None,
         spec: list[tuple[int, str]]) -> ParsedDoc:
    parts, lines, sections, pos = [], [], [], 0
    for level, title in spec:
        sections.append(Section(level, title, pos))
        for txt in (title, f"{doc_id} {BODY}"):
            lines.append(Line(pos, pos + len(txt)))
            parts.append(txt)
            pos += len(txt) + 1
    text = "\n".join(parts)
    for i, s in enumerate(sections):
        s.end = next((t.start for t in sections[i + 1:] if t.level <= s.level), len(text))
    meta = {"doc_type": doc_type, "sha256": f"{zlib.crc32(doc_id.encode()):08x}" * 8, "title": f"Title {doc_id}",
            "url": f"https://example.com/{doc_id}"}
    meta |= {"ticker": ticker} if ticker else {}
    meta |= {"period_end": period} if period else {}
    return ParsedDoc(doc_id, meta, text, lines, sections)


FILING = [(1, "Item 1. Business"), (1, "Item 1A. Risk Factors"), (2, "Our suppliers may fail."),
          (1, "Item 7. Management's Discussion and Analysis")]
DOCS = [
    _doc("AAPL_2026", "AAPL", "10-K", "2026-09-26", FILING),
    _doc("AAPL_2025", "AAPL", "10-K", "2025-09-27", FILING),
    _doc("AAPL_Q", "AAPL", "10-Q", "2026-06-27", [(1, "Part I, Item 2. Management's Discussion")]),
    _doc("MSFT_2026", "MSFT", "10-K", "2026-06-30", FILING),
    _doc("BAP_2025", "BAP", "20-F", "2025-12-31", [(1, "Item 4. INFORMATION ON THE COMPANY")]),
    _doc("AGG", "AGG", "etf_factsheet", None, [(1, "Page 1")]),
    _doc("POL", None, "internal_policy", None, [(1, "1. Límites")]),
    _doc("GUIDE", None, "investor_education", None, [(1, "Rebalancing")]),
]


def build_toy_index(tmp_path, monkeypatch) -> str:
    stats = {"provider": "local", "tokens": 0, "api_calls": 0, "cache_hits": 0, "usd_estimate": 0.0}
    for mod in (ingestion_pipeline, index_mod):
        monkeypatch.setattr(mod, "INDEXES", tmp_path / "indexes")
        monkeypatch.setattr(mod, "QDRANT", tmp_path / "qdrant")
    monkeypatch.setattr(ingestion_pipeline, "load_all_parsed", lambda: list(DOCS))
    monkeypatch.setattr(ingestion_pipeline, "_embed", lambda model, texts: (_embed(texts), stats))
    monkeypatch.setattr(stages, "Embedder", ToyEmbedder)
    return ingestion_pipeline.build_index(CFG)


@pytest.fixture
def retriever(tmp_path, monkeypatch):
    r = Retriever(build_toy_index(tmp_path, monkeypatch), BOTH, tau=None)
    yield r
    r.close()


def _docs(result) -> set[str]:
    return {h.chunk.doc_id for h in result.hits}


def test_ticker_keeps_policies_and_guides_and_drops_other_tickers(retriever):
    q = "supply chain currency risk"
    assert "MSFT_2026" in _docs(retriever.search(q))          # it does match without the filter
    got = _docs(retriever.search(q, filters=Filters(ticker="aapl")))
    assert got == {"AAPL_2026", "AAPL_2025", "AAPL_Q", "POL", "GUIDE"}


def test_section_kind_is_strict(retriever):
    hits = retriever.search("supply chain", filters=Filters(section_kind="risk_factor")).hits
    assert {h.chunk.meta["section_kind"] for h in hits} == {"risk_factor"}
    assert {h.chunk.doc_id for h in hits} == {"AAPL_2026", "AAPL_2025", "MSFT_2026"}   # no policy slips through


def test_latest_picks_the_2026_10k(retriever):
    got = _docs(retriever.search("supply chain", filters=Filters(ticker="AAPL", doc_type="10-K", latest=True)))
    assert got == {"AAPL_2026"}
    got = _docs(retriever.search("supply chain", filters=Filters(latest=True)))
    assert got == {d.doc_id for d in DOCS} - {"AAPL_2025"}     # only the superseded filing goes


def test_adding_a_filter_never_brings_a_document_back(retriever):
    docs = retriever.doc_meta
    for base in (Filters(ticker="AAPL"), Filters(ticker="TSLA")):
        allowed = set(apply_filters(base, docs))
        for extra in ({"latest": True}, {"doc_type": "10-K"}, {"doc_type": "internal_policy"},
                      {"section_kind": "mdna"}):
            assert set(apply_filters(Filters(ticker=base.ticker, **extra), docs)) <= allowed


def test_filters_that_exclude_everything_return_nothing(retriever):
    res = retriever.search("supply chain", filters=Filters(ticker="AAPL", section_kind="factsheet"))
    assert res.hits == [] and res.trace["candidates"] == [] and res.confidence == float("-inf")


def test_dense_gets_query_and_bm25_gets_query_en(retriever, monkeypatch):
    seen = []
    real = retriever.lexical.search
    monkeypatch.setattr(retriever.lexical, "search", lambda q, n, mask: seen.append(q) or real(q, n, mask))
    retriever.search("riesgo cambiario", query_en="currency risk")
    retriever.search("solo español")
    assert retriever.dense.embedder.queries == ["riesgo cambiario", "solo español"]
    assert seen == ["currency risk", "solo español"]


def test_document_metadata_does_not_carry_chunk_level_keys(retriever):
    assert all(not {"section_id", "section_kind"} & m.keys() for m in retriever.doc_meta.values())
    assert retriever.doc_meta["AAPL_2026"]["period_end"] == "2026-09-26"


def test_explicit_filters_override_the_rules(retriever):
    retriever.cfg["metadata_filter"] = True
    q = "riesgos de Microsoft"
    assert _docs(retriever.search(q)) == {"MSFT_2026", "POL", "GUIDE"}
    assert "MSFT_2026" not in _docs(retriever.search(q, filters=Filters(ticker="AAPL")))
    assert "AAPL_2026" in _docs(retriever.search("riesgos"))    # no company named -> no filter


def test_annual_rule_keeps_the_20f_of_a_foreign_issuer(retriever):
    allowed, why = allowed_docs("Compara el reporte anual de Apple y de Credicorp", retriever.doc_meta)
    assert set(allowed) == {"AAPL_2026", "BAP_2025", "POL", "GUIDE"}
    assert why["tickers"] == ["AAPL", "BAP"]
