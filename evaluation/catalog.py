"""Rule-extracted catalog of answerable targets, the raw material for the golden set.

Ground truth comes from document structure, never from an LLM: each catalog item is a real section (risk factor
heading, policy section, guide heading) or a real line (fact sheet field) with its exact offsets. Questions are
then written on top of catalog items; their evidence points back to these spans.

Run:  uv run python -m evaluation.catalog > eval/golden/catalog.txt
"""
from __future__ import annotations

import json
import re

from common.paths import GOLDEN
from ingestion.parse import load_all_parsed

FACTSHEET_FIELDS = re.compile(r"(expense ratio|number of holdings|benchmark|fund inception|net assets|"
                              r"distribution yield|effective duration|30 day sec yield|weighted avg|ytm)", re.I)


def build_catalog() -> list[dict]:
    items = []
    docs = load_all_parsed()
    latest = {}
    for d in docs:
        if d.meta.get("doc_type") in ("10-K", "10-Q"):
            key = (d.meta["ticker"], d.meta["doc_type"])
            if key not in latest or d.meta["period_end"] > latest[key].meta["period_end"]:
                latest[key] = d
    for d in docs:
        dt = d.meta.get("doc_type")
        if dt in ("10-K", "10-Q"):
            if latest[(d.meta["ticker"], dt)] is not d:
                continue
            for l1 in [s for s in d.sections if s.level == 1 and "risk factors" in s.title.lower()]:
                for s in d.sections:
                    if s.level == 2 and l1.start <= s.start < l1.end and s.end - s.start > 600:
                        items.append({"doc_id": d.doc_id, "kind": "risk_factor", "section": s.title,
                                      "chars": s.end - s.start})
        elif dt in ("internal_policy", "investor_education"):
            for s in d.sections:
                items.append({"doc_id": d.doc_id, "kind": "section", "section": s.title, "chars": s.end - s.start,
                              "preview": d.text[s.start:s.end][len(s.title):len(s.title) + 160].strip()})
        elif dt == "etf_factsheet":
            for ln in d.lines:
                t = d.text[ln.start:ln.end]
                if FACTSHEET_FIELDS.search(t) and len(t) < 160:
                    items.append({"doc_id": d.doc_id, "kind": "field", "quote": t})
    return items


if __name__ == "__main__":
    cat = build_catalog()
    GOLDEN.mkdir(parents=True, exist_ok=True)
    with open(GOLDEN / "catalog.jsonl", "w", encoding="utf-8") as f:
        for it in cat:
            f.write(json.dumps(it, ensure_ascii=False) + "\n")
    for it in cat:
        print(it["doc_id"], "|", it["kind"], "|", it.get("section") or it.get("quote"), "|", it.get("preview", ""))
