"""Section classification: the ONE definition of `section_kind`, shared by chunking (chunk metadata, retrieval
filters), company-db (risk_factors table) and the golden-set catalog.

Rules come from the structure the parser already exposes (level 1 = Item / top heading, level 2 = bold
sub-heading), never from content heuristics or an LLM, so the result is deterministic for a given PARSE_VERSION.

  10-K   Item 1 business · Item 7 mdna · Item 8 financial_statements · other Items item.
         Inside Item 1A, level-2 sections longer than RISK_MIN_CHARS are risk factors; shorter ones are
         category headings ("Macroeconomic and Industry Risks") and stay `item`.
  10-Q   Part I Item 1 financial_statements · Part I Item 2 mdna · Part II Item 1A risk rule · other Items item.
  20-F   Item 4 business · Item 5 mdna · Item 18 financial_statements · other Items item.
         Risks live in Item 3 ("Key Information"), where the sub-heading "3. D Risk Factors" sits at the same
         level as the risk titles, so the risk rule applies to the level-2 sections AFTER that heading, up to the
         next lettered sub-heading of Item 3 ("3. E...") or the end of Item 3.
  internal_policy -> policy · investor_education -> guide · etf_factsheet -> factsheet · anything else -> other.

Level-2 sections inherit the kind of their Item unless the risk rule applies. The Item 1A heading itself (and
its intro text before the first sub-heading) is `item`: only individual risk factors are `risk_factor`.

See docs/specs/SPEC-knowledge-index.md, change C3.
"""
from __future__ import annotations

import re
from dataclasses import dataclass

from rag.ingestion.parse import ParsedDoc, Section

SECTION_KINDS = ("risk_factor", "mdna", "financial_statements", "business", "item", "policy", "guide",
                 "factsheet", "other")

RISK_MIN_CHARS = 600  # same threshold the golden-set catalog used: shorter level-2 sections are category headings

DOC_TYPE_KIND = {"internal_policy": "policy", "investor_education": "guide", "etf_factsheet": "factsheet"}

# Item kinds by form; keys are (part, item) for 10-Q and item for the others. Unlisted Items are `item`.
ITEM_KINDS = {
    "10-K": {"1": "business", "7": "mdna", "8": "financial_statements"},
    "10-Q": {("I", "1"): "financial_statements", ("I", "2"): "mdna"},
    "20-F": {"4": "business", "5": "mdna", "18": "financial_statements"},
}
RISK_ITEM = {"10-K": "1A", "10-Q": ("II", "1A"), "20-F": "3"}

ITEM_TITLE_RE = re.compile(r"^(?:Part\s+(I{1,3}|IV),\s*)?Item\s+(\d{1,2}[A-C]?)\b", re.I)
F20_RISK_HEADING_RE = re.compile(r"^3\.\s*D\.?\s*Risk\s+Factors\b", re.I)    # "3. DRisk Factors" (sic)
F20_LETTERED_RE = re.compile(r"^3\.\s*[A-Z](?:\.|\s|(?=[A-Z][a-z]))")          # "3. BCapitalization ..."


@dataclass(frozen=True)
class SectionInfo:
    section_id: str              # f"{doc_id}#s{n:04d}", stable for a given PARSE_VERSION
    kind: str                    # one of SECTION_KINDS
    title: str
    path: tuple[str, ...]        # titles from the top-level section down to this one
    start: int                   # offsets into the parsed text, same coordinate system as chunks and golden spans
    end: int


def _item_key(title: str, doc_type: str):
    """'Part II, Item 1A. Risk Factors' -> ('II', '1A') for 10-Q, '1A' otherwise; None if not an Item heading."""
    m = ITEM_TITLE_RE.match(title)
    if not m:
        return None
    item = m.group(2).upper()
    if doc_type == "10-Q":
        return ((m.group(1) or "").upper(), item)
    return item


def _sec_kinds(doc: ParsedDoc, doc_type: str) -> list[str]:
    item_kinds, risk_item = ITEM_KINDS[doc_type], RISK_ITEM[doc_type]
    kinds: list[str] = []
    parent_kind, in_risk_item, risk_zone = "item", False, False
    for s in doc.sections:
        if s.level == 1:
            key = _item_key(s.title, doc_type)
            parent_kind = item_kinds.get(key, "item")
            in_risk_item = key == risk_item
            risk_zone = in_risk_item and doc_type != "20-F"  # 10-K/10-Q: the whole Item; 20-F: after "3. D"
            kinds.append(parent_kind)
            continue
        if in_risk_item and doc_type == "20-F":
            if F20_RISK_HEADING_RE.match(s.title):
                risk_zone = True
                kinds.append(parent_kind)  # the "D. Risk Factors" heading + intro is not a risk itself
                continue
            if risk_zone and F20_LETTERED_RE.match(s.title):
                risk_zone = False          # next lettered sub-heading of Item 3 ends the risk factors
        if risk_zone and s.end - s.start > RISK_MIN_CHARS:
            kinds.append("risk_factor")
        else:
            kinds.append(parent_kind)
    return kinds


def classify(doc: ParsedDoc) -> list[SectionInfo]:
    """Classify every section of a parsed document, in document order."""
    doc_type = doc.meta.get("doc_type", "")
    if doc_type in ITEM_KINDS:
        kinds = _sec_kinds(doc, doc_type)
    else:
        kinds = [DOC_TYPE_KIND.get(doc_type, "other")] * len(doc.sections)
    out: list[SectionInfo] = []
    parent: Section | None = None
    for n, (s, kind) in enumerate(zip(doc.sections, kinds, strict=True)):
        if s.level <= 1:
            parent = s
            path: tuple[str, ...] = (s.title,)
        elif parent is not None and parent.start <= s.start < parent.end:
            path = (parent.title, s.title)
        else:
            path = (s.title,)    # sub-heading before any top-level heading (web pages)
        out.append(SectionInfo(f"{doc.doc_id}#s{n:04d}", kind, s.title, path, s.start, s.end))
    return out
