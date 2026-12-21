"""Stage 3 of ingestion: parsed documents -> chunks. Every strategy is selectable from the experiment config.

Chunks always keep (start, end) offsets into the parsed text, so evaluation is chunking-independent, and the
offsets are exact: parsed.text[start:end] == chunk.text (CHUNK_VERSION 2; v1 offsets still covered the whitespace
that was stripped from the text). The contextual header is prepended only to the text that gets embedded /
indexed, never to the offsets. Each chunk carries the `section_id` / `section_kind` of the deepest classified
section (rag.ingestion.sections) containing its start, where heading lines at the start of the chunk are skipped: a
heading-only section (e.g. the risk category "Macroeconomic Risks") glued to the next section would otherwise
label the chunk with the category instead of the risk factor it actually contains.

Strategies
  fixed    : sliding window of N chars, ignores structure (naive baseline, may cut mid-word / mid-sentence)
  lines    : packs whole lines up to N chars, overlap carried as whole lines; never cuts mid-line
  section  : like `lines` but never crosses a section boundary (Item / sub-heading / page / markdown heading)
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from rag.ingestion.parse import ParsedDoc
from rag.ingestion.sections import SectionInfo, classify

CHUNK_VERSION = 2  # part of the index hash: bump whenever chunk text, offsets or metadata change meaning
META_KEYS = ("ticker", "company", "doc_type", "period_end", "filing_date", "language", "source", "title", "url")


@dataclass
class Chunk:
    chunk_id: str
    doc_id: str
    start: int
    end: int
    text: str
    header: str
    embed_text: str
    section_path: list[str]
    page: int | None
    meta: dict = field(default_factory=dict)


# ------------------------------------------------------------------ span builders (return [(start, end)])
def _fixed_spans(text: str, a: int, b: int, size: int, overlap: int) -> list[tuple[int, int]]:
    step = max(size - overlap, 1)
    return [(s, min(s + size, b)) for s in range(a, b, step) if text[s:min(s + size, b)].strip()]


def _split_long(text: str, a: int, b: int, size: int) -> list[tuple[int, int]]:
    """A single line longer than `size`: cut at sentence ends, else at spaces."""
    out, s = [], a
    while b - s > size:
        window = text[s:s + size]
        cut = max(window.rfind(". "), window.rfind("; "))
        if cut < size * 0.4:
            cut = window.rfind(" ")
        cut = s + (cut + 1 if cut > 0 else size)
        out.append((s, cut))
        s = cut
    out.append((s, b))
    return out


def _line_spans(doc: ParsedDoc, a: int, b: int, size: int, overlap: int) -> list[tuple[int, int]]:
    units: list[tuple[int, int]] = []
    for ln in doc.lines:
        if ln.end <= a or ln.start >= b:
            continue
        s, e = max(ln.start, a), min(ln.end, b)
        units += _split_long(doc.text, s, e, size) if e - s > size else [(s, e)]
    spans, cur = [], []
    for u in units:
        if cur and u[1] - cur[0][0] > size:
            spans.append((cur[0][0], cur[-1][1]))
            carry = []
            for prev in reversed(cur):  # overlap: carry trailing whole units up to `overlap` chars
                if sum(x[1] - x[0] for x in carry) + (prev[1] - prev[0]) > overlap:
                    break
                carry.insert(0, prev)
            cur = carry
        cur.append(u)
    if cur:
        spans.append((cur[0][0], cur[-1][1]))
    return spans


def _section_segments(doc: ParsedDoc, min_chars: int) -> list[tuple[int, int]]:
    cuts = sorted({0, len(doc.text), *[s.start for s in doc.sections]})
    segs = [(cuts[i], cuts[i + 1]) for i in range(len(cuts) - 1) if cuts[i + 1] > cuts[i]]
    merged: list[tuple[int, int]] = []
    pending = None
    for s, e in segs:  # heading-only / tiny segments are glued to the next one
        if pending is not None:
            s = pending
            pending = None
        if e - s < min_chars:
            pending = s
            continue
        merged.append((s, e))
    if pending is not None:
        if merged:
            merged[-1] = (merged[-1][0], len(doc.text))
        else:
            merged.append((pending, len(doc.text)))
    return merged


# ------------------------------------------------------------------ metadata helpers
def section_path(doc: ParsedDoc, pos: int) -> list[str]:
    path: dict[int, str] = {}
    for s in doc.sections:
        if s.start <= pos < s.end:
            path[s.level] = s.title
    return [path[k] for k in sorted(path)]


def section_at(sections: list[SectionInfo], pos: int) -> SectionInfo | None:
    """Deepest classified section containing `pos` (sections are in document order, children after parents)."""
    best = None
    for s in sections:
        if s.start > pos:
            break
        if pos < s.end and (best is None or len(s.path) >= len(best.path)):
            best = s
    return best


def heading_spans(doc: ParsedDoc) -> list[tuple[int, int]]:
    """(start, end) of the line each section starts with, i.e. its heading, in document order."""
    line_end = {ln.start: ln.end for ln in doc.lines}
    return sorted((sec.start, line_end.get(sec.start, sec.start)) for sec in doc.sections)


def body_start(headings: list[tuple[int, int]], s: int, e: int) -> int:
    """First position in [s, e) that is not on a section heading line (s if the chunk is only headings)."""
    pos = s
    for hs, he in headings:
        if hs > pos:
            break
        if hs <= pos <= he:
            pos = he + 1   # the next line starts after the "\n" that ends the heading
    return pos if pos < e else s


def page_of(doc: ParsedDoc, pos: int) -> int | None:
    if not doc.pages:
        return None
    for i, (s, e) in enumerate(doc.pages):
        if s <= pos < e:
            return i + 1
    return len(doc.pages)


def make_header(doc: ParsedDoc, path: list[str]) -> str:
    title = doc.meta.get("title", doc.doc_id)
    parts = [title] + [p[:200] for p in path if not p.startswith("Page ")]
    return "[" + " › ".join(parts) + "]"


# ------------------------------------------------------------------ public API
def chunk_document(doc: ParsedDoc, cfg: dict) -> list[Chunk]:
    strategy = cfg["chunker"]
    size, overlap = int(cfg["chunk_size"]), int(cfg.get("overlap", 0))
    n = len(doc.text)
    if strategy == "fixed":
        spans = _fixed_spans(doc.text, 0, n, size, overlap)
    elif strategy == "lines":
        spans = _line_spans(doc, 0, n, size, overlap)
    elif strategy == "section":
        spans = []
        for a, b in _section_segments(doc, int(cfg.get("min_section_chars", 300))):
            spans += _line_spans(doc, a, b, size, overlap)
    else:
        raise ValueError(f"unknown chunker {strategy!r}")

    use_header = bool(cfg.get("contextual_header", False))
    sha16 = doc.meta["sha256"][:16]
    meta = {k: doc.meta[k] for k in META_KEYS if k in doc.meta}
    sections, headings = classify(doc), heading_spans(doc)
    chunks = []
    for i, (s, e) in enumerate(spans):
        raw = doc.text[s:e]
        body = raw.strip()
        if len(re.sub(r"\W", "", body)) < 20:
            continue  # page debris / separators
        s += len(raw) - len(raw.lstrip())  # offsets follow the stripped text exactly
        e = s + len(body)
        anchor = body_start(headings, s, e)
        path = section_path(doc, anchor)
        header = make_header(doc, path)
        sec = section_at(sections, anchor)
        chunks.append(Chunk(
            chunk_id=f"{sha16}#c{i:05d}", doc_id=doc.doc_id, start=s, end=e, text=body, header=header,
            embed_text=f"{header}\n{body}" if use_header else body,
            section_path=path, page=page_of(doc, s),
            meta={**meta, "section_id": sec.section_id if sec else None,
                  "section_kind": sec.kind if sec else "other"},
        ))
    return chunks
