"""Chunking (rag/ingestion/chunking.py): exact offsets (C4) and section metadata from `classify` (C3).

Exact offsets matter because evaluation and citations map chunks back to golden spans by (start, end): with v1
offsets the span still covered the whitespace stripped from the text. The corpus test checks 100% of the chunks
of every parsed document and skips when no parsed corpus is available.
"""
from __future__ import annotations

import pytest

from rag.ingestion import chunking, parse, pipeline
from rag.ingestion.chunking import chunk_document
from rag.ingestion.parse import Line, ParsedDoc, Section
from rag.ingestion.sections import classify

CONFIGS = [
    {"chunker": "fixed", "chunk_size": 1000, "overlap": 0},
    {"chunker": "section", "chunk_size": 1000, "overlap": 150},
]
SYNTHETIC_CONFIGS = [
    {"chunker": "fixed", "chunk_size": 97, "overlap": 13},
    {"chunker": "lines", "chunk_size": 120, "overlap": 40},
    {"chunker": "section", "chunk_size": 120, "overlap": 40, "min_section_chars": 30},
]


def _doc() -> ParsedDoc:
    """A small 10-K: cover text before the first Item, Item 1A with a category heading and two risk factors."""
    risk_a = " ".join(f"Supply chain disruption number {i} could reduce our margins." for i in range(14))
    risk_b = " ".join(f"Currency move number {i} may hurt reported revenue." for i in range(14))
    raw = [
        ("UNITED STATES SECURITIES AND EXCHANGE COMMISSION   annual report cover page text", False, None),
        ("Item 1A. Risk Factors", True, 1),
        ("The following risks could affect our business. Read them carefully before investing.", False, None),
        ("Macroeconomic Risks", True, 2),
        ("Supply chain risks are significant.", True, 2),
        (risk_a, False, None),
        ("Currency risks are significant.", True, 2),
        (risk_b, False, None),
        ("Item 7. Management's Discussion and Analysis", True, 1),
        ("Revenue grew in every segment.    " * 6, False, None),
    ]
    parts, lines, sections, pos = [], [], [], 0
    for txt, bold, level in raw:
        if level:
            sections.append(Section(level, txt, pos))
        lines.append(Line(pos, pos + len(txt), bold=bold))
        parts.append(txt)
        pos += len(txt) + 1
    text = "\n".join(parts)
    for i, s in enumerate(sections):
        s.end = next((t.start for t in sections[i + 1:] if t.level <= s.level), len(text))
    meta = {"doc_type": "10-K", "ticker": "TEST", "sha256": "ab" * 32, "title": "Test 10-K"}
    return ParsedDoc("TEST_10-K_2026-01-01", meta, text, lines, sections)


@pytest.mark.parametrize("cfg", SYNTHETIC_CONFIGS, ids=lambda c: c["chunker"])
def test_offsets_are_exact(cfg):
    doc = _doc()
    chunks = chunk_document(doc, cfg)
    assert chunks
    for c in chunks:
        assert doc.text[c.start:c.end] == c.text
        assert c.text == c.text.strip() and c.text
        assert c.end - c.start == len(c.text)


@pytest.mark.parametrize("cfg", SYNTHETIC_CONFIGS, ids=lambda c: c["chunker"])
def test_section_metadata_comes_from_the_section_of_the_chunk_start(cfg):
    doc = _doc()
    by_id = {s.section_id: s for s in classify(doc)}
    for c in chunk_document(doc, cfg):
        sec_id, kind = c.meta["section_id"], c.meta["section_kind"]
        if c.start < doc.sections[0].start:
            assert (sec_id, kind) == (None, "other")     # cover text before the first Item
            continue
        sec = by_id[sec_id]
        assert sec.kind == kind
        assert sec.start <= c.start < sec.end
        # deepest: no other section that contains the start is nested inside this one
        assert not any(o is not sec and sec.start <= o.start <= c.start < o.end for o in by_id.values()), c.start


def test_section_kinds_on_synthetic_doc():
    doc = _doc()
    chunks = chunk_document(doc, {"chunker": "section", "chunk_size": 2000, "overlap": 0, "min_section_chars": 30})
    kinds = {c.meta["section_kind"] for c in chunks}
    assert {"risk_factor", "mdna", "other"} <= kinds
    risk = [c for c in chunks if c.meta["section_kind"] == "risk_factor"]
    assert {c.section_path[-1] for c in risk} == {"Supply chain risks are significant.",
                                                    "Currency risks are significant."}
    assert len({id(c.meta) for c in chunks}) == len(chunks)   # meta is per chunk, not one shared dict


def test_chunk_version_is_part_of_the_index_id(monkeypatch):
    docs = [_doc()]
    cfg = {"chunker": "fixed", "chunk_size": 1000, "overlap": 0, "embedding_model": "m"}
    assert chunking.CHUNK_VERSION == 2
    v2 = pipeline.index_id_for(cfg, docs)
    monkeypatch.setattr(pipeline, "CHUNK_VERSION", 1)
    assert pipeline.index_id_for(cfg, docs) != v2


# ------------------------------------------------------------------ real corpus
@pytest.fixture(scope="module")
def corpus() -> list[ParsedDoc]:
    if not (parse.PARSED / "manifest.json").exists():
        pytest.skip("no parsed corpus (set ASESORIA_CORPUS_DIR or run rag.ingestion.parse)")
    return parse.load_all_parsed()


@pytest.mark.parametrize("cfg", CONFIGS, ids=lambda c: c["chunker"])
def test_corpus_offsets_are_exact_for_every_chunk(corpus, cfg):
    assert any(d.meta["doc_type"] == "20-F" for d in corpus)
    total, bad, docs_without_chunks = 0, [], []
    kinds = set()
    for d in corpus:
        chunks = chunk_document(d, cfg)
        if not chunks:
            docs_without_chunks.append(d.doc_id)
        for c in chunks:
            total += 1
            if d.text[c.start:c.end] != c.text:
                bad.append(c.chunk_id)
            assert c.meta["section_kind"], c.chunk_id
            kinds.add(c.meta["section_kind"])
    assert total > 1000
    assert bad == []
    assert docs_without_chunks == []
    assert {"risk_factor", "mdna", "financial_statements", "business", "policy", "guide", "factsheet"} <= kinds
