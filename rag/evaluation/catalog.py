"""Rule-extracted catalog of answerable targets, the raw material for the golden set.

Ground truth comes from document structure, never from an LLM: each catalog item is a real section (risk factor,
policy section, guide heading) or a real line (fact sheet field) with its exact offsets. Questions are then
written on top of catalog items; their evidence points back to these spans.

Risk factors and sections come from `rag.ingestion.sections.classify`, the single definition of `section_kind`
(KI-4), and carry its stable `section_id`; this is how the 20-F's risk factors (Item 3.D) enter the catalog.
Only the latest 10-K / 10-Q / 20-F per ticker is cataloged (the golden set asks about "the latest report").

Run:  uv run python -m rag.evaluation.catalog > rag/golden/catalog.txt
"""
from __future__ import annotations

import json
import re

from common.paths import GOLDEN
from rag.ingestion.parse import SEC_FORMS, load_all_parsed
from rag.ingestion.sections import classify

FACTSHEET_FIELDS = re.compile(r"(expense ratio|number of holdings|benchmark|fund inception|net assets|"
                              r"distribution yield|effective duration|30 day sec yield|weighted avg|ytm)", re.I)


def _latest_filings(docs) -> dict[tuple[str, str], object]:
    """(ticker, form) -> its most recent filing."""
    latest = {}
    for d in docs:
        if d.meta.get("doc_type") in SEC_FORMS:
            key = (d.meta["ticker"], d.meta["doc_type"])
            if key not in latest or d.meta["period_end"] > latest[key].meta["period_end"]:
                latest[key] = d
    return latest


def _risk_items(d) -> list[dict]:
    return [{"doc_id": d.doc_id, "kind": "risk_factor", "section_id": s.section_id, "section": s.title,
             "chars": s.end - s.start} for s in classify(d) if s.kind == "risk_factor"]


def _section_items(d) -> list[dict]:
    return [{"doc_id": d.doc_id, "kind": "section", "section_id": s.section_id, "section": s.title,
             "chars": s.end - s.start, "preview": d.text[s.start:s.end][len(s.title):len(s.title) + 160].strip()}
            for s in classify(d)]


def _factsheet_items(d) -> list[dict]:
    lines = (d.text[ln.start:ln.end] for ln in d.lines)
    return [{"doc_id": d.doc_id, "kind": "field", "quote": t} for t in lines
            if FACTSHEET_FIELDS.search(t) and len(t) < 160]


def build_catalog() -> list[dict]:
    """Risk factors of the latest filing of each form, sections of policies and guides, fact sheet field lines."""
    items = []
    docs = load_all_parsed()
    latest = _latest_filings(docs)
    for d in docs:
        dt = d.meta.get("doc_type")
        if dt in SEC_FORMS:
            if latest[(d.meta["ticker"], dt)] is d:
                items += _risk_items(d)
        elif dt in ("internal_policy", "investor_education"):
            items += _section_items(d)
        elif dt == "etf_factsheet":
            items += _factsheet_items(d)
    return items


if __name__ == "__main__":
    cat = build_catalog()
    GOLDEN.mkdir(parents=True, exist_ok=True)
    with open(GOLDEN / "catalog.jsonl", "w", encoding="utf-8") as f:
        for it in cat:
            f.write(json.dumps(it, ensure_ascii=False) + "\n")
    for it in cat:
        print(it["doc_id"], "|", it["kind"], "|", it.get("section") or it.get("quote"), "|", it.get("preview", ""))
