"""Where a cited source sits in the parsed corpus, so M1 compares it with the golden evidence spans.

  [S#] a document fragment: its chunk_id -> (doc_id, start, end) from the adopted index's chunks.jsonl
  [F#] a risk factor or filing fact with doc_id and section_id -> that section's offsets (rag.ingestion.sections)
Citations of figures, policies or prices without a location ([P#], [M#], XBRL facts) are not passages: skipped.
"""
from __future__ import annotations

import json
from functools import cache

from common.paths import INDEXES
from evaluator.metrics import Span
from rag.evaluation.golden import Evidence
from rag.ingestion.parse import load_parsed
from rag.ingestion.sections import classify
from rag.retrieval.pipeline import load_runtime


@cache
def _chunk_offsets(index_id: str) -> dict[str, Span]:
    path = INDEXES / index_id / "chunks.jsonl"
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as f:
        rows = (json.loads(line) for line in f)
        return {r["chunk_id"]: Span(r["doc_id"], r["start"], r["end"]) for r in rows}


@cache
def _sections(doc_id: str) -> dict[str, Span]:
    try:
        doc = load_parsed(doc_id)
    except FileNotFoundError:
        return {}
    return {s.section_id: Span(doc_id, s.start, s.end) for s in classify(doc)}


def cited_spans(citations: list[dict], index_id: str | None = None) -> list[Span]:
    chunks = _chunk_offsets(index_id or str(load_runtime().get("index_id")))
    spans = []
    for c in citations:
        if c.get("chunk_id") in chunks:
            spans.append(chunks[c["chunk_id"]])
        elif c.get("doc_id") and c.get("section_id"):
            span = _sections(c["doc_id"]).get(c["section_id"])
            if span:
                spans.append(span)
    return spans


def cited_passages(citations: list[dict], index_id: str | None = None) -> list[str]:
    """The full text of every cited document fragment. The trace cuts a long tool result, so without this the judge
    could miss a passage the advisor did see."""
    chunks = _chunk_offsets(index_id or str(load_runtime().get("index_id")))
    spans = [(c, chunks[c["chunk_id"]]) for c in citations if c.get("chunk_id") in chunks]
    return [f"[{c.get('id')}] {load_parsed(s.doc_id).text[s.start:s.end]}" for c, s in spans]


def reference_text(evidence: list[Evidence], max_chars: int = 1500) -> str | None:
    """The text of the first span of each evidence item, for the judge."""
    parts = []
    for ev in evidence:
        doc_id, start, end = ev.spans[0]
        parts.append(f"[{ev.label}] {load_parsed(doc_id).text[start:end][:max_chars]}")
    return "\n\n".join(parts) or None
