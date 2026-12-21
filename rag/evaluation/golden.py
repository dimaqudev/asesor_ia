"""Golden set loading: resolve evidence to character spans in the parsed text, validate, split by group.

An evidence item may also name the catalog `section_id` (rag.ingestion.sections.classify). It is then resolved by
that id and its `section` title must match, so a re-parse that renumbers sections fails loudly instead of moving the
truth.
Cases with `status: proposed` still need a human review and must not back an adoption decision; cases without a
status (all of v1) are reviewed.

Run (validation):  uv run python -m rag.evaluation.golden rag/golden/retrieval_v1.yaml
"""
from __future__ import annotations

import hashlib
import re
import sys
from dataclasses import dataclass, field

import yaml

from rag.ingestion.parse import ParsedDoc, load_all_parsed
from rag.ingestion.sections import classify

TEST_FRACTION = 0.3
STATUSES = ("reviewed", "proposed")


@dataclass
class Evidence:
    spans: list[tuple[str, int, int]]  # (doc_id, start, end); any of them satisfies this evidence item
    label: str


@dataclass
class Case:
    id: str
    q: str
    lang: str
    stratum: str
    group: str
    answerable: bool
    split: str
    evidence: list[Evidence] = field(default_factory=list)
    status: str = "reviewed"           # reviewed | proposed


def _canon(s: str) -> str:
    return s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')


def _title(s: str) -> str:
    return re.sub(r"\s+", " ", _canon(s)).strip()


def _normalised(text: str) -> tuple[str, list[int]]:
    """Collapse whitespace runs to one space; keep a map from normalised index -> original index."""
    out, idx, prev_space = [], [], False
    for i, ch in enumerate(_canon(text)):
        if ch.isspace():
            if prev_space:
                continue
            out.append(" ")
            prev_space = True
        else:
            out.append(ch)
            prev_space = False
        idx.append(i)
    return "".join(out), idx


def split_for(group: str) -> str:
    h = int(hashlib.sha256(group.encode()).hexdigest()[:8], 16) / 0xFFFFFFFF
    return "test" if h < TEST_FRACTION else "dev"


class Resolver:
    def __init__(self, docs: list[ParsedDoc]):
        self.docs = {d.doc_id: d for d in docs}
        self._norm: dict[str, tuple[str, list[int]]] = {}

    def _norm_doc(self, doc_id: str):
        if doc_id not in self._norm:
            self._norm[doc_id] = _normalised(self.docs[doc_id].text)
        return self._norm[doc_id]

    def resolve(self, item: dict) -> Evidence:
        doc_ids = item["doc"] if isinstance(item["doc"], list) else [item["doc"]]
        quotes = item.get("quote", [])
        quotes = quotes if isinstance(quotes, list) else [quotes]     # several quotes: any of them is enough
        matched: set[str] = set()
        spans = []
        for doc_id in doc_ids:
            if doc_id not in self.docs:
                raise ValueError(f"unknown doc {doc_id}")
            if "section_id" in item:
                spans += self._catalog_section(doc_id, item)
            elif "section" in item:
                spans += self._section(doc_id, item["section"])
            else:
                spans += self._quotes(doc_id, quotes, matched)
        if missing := [q for q in quotes if q not in matched]:
            raise ValueError(f"evidence not found: {missing}")
        label = item.get("section") or quotes[0]
        if not spans:
            raise ValueError(f"evidence not found: {item}")
        return Evidence(spans, label[:80])

    def _catalog_section(self, doc_id: str, item: dict) -> list[tuple[str, int, int]]:
        """Every classified section with that catalog id whose title matches."""
        return [(doc_id, s.start, s.end) for s in classify(self.docs[doc_id])
                if s.section_id == item["section_id"] and _title(s.title).startswith(_title(item["section"]))]

    def _section(self, doc_id: str, section: str) -> list[tuple[str, int, int]]:
        """The first parsed section whose title starts with `section`."""
        want = _title(section)
        for s in self.docs[doc_id].sections:
            if _title(s.title).startswith(want):
                return [(doc_id, s.start, s.end)]
        return []

    def _quotes(self, doc_id: str, quotes: list[str], matched: set[str]) -> list[tuple[str, int, int]]:
        """Every occurrence of every quote (normalised); the quotes found are added to `matched`."""
        norm, idx = self._norm_doc(doc_id)
        spans = []
        for quote in quotes:
            found = [(doc_id, idx[m.start()], idx[m.end() - 1] + 1)
                     for m in re.finditer(re.escape(_title(quote)), norm)]
            matched |= {quote} if found else set()
            spans += found
        return spans


def load_golden(path: str, split: str | None = None) -> list[Case]:
    data = yaml.safe_load(open(path, encoding="utf-8"))
    resolver = Resolver(load_all_parsed())
    cases, errors = [], []
    for c in data["cases"]:
        try:
            ev = [resolver.resolve(e) for e in c.get("evidence", [])]
        except ValueError as e:
            errors.append(f"{c['id']}: {e}")
            continue
        answerable = c.get("answerable", True)
        if answerable and not ev:
            errors.append(f"{c['id']}: answerable case without evidence")
        status = c.get("status", "reviewed")
        if status not in STATUSES:
            errors.append(f"{c['id']}: unknown status {status!r}")
        cases.append(Case(c["id"], c["q"], c["lang"], c["stratum"], c["group"], answerable,
                          split_for(c["group"]), ev, status))
    if errors:
        raise ValueError("golden set invalid:\n  " + "\n  ".join(errors))
    return [c for c in cases if split in (None, "all") or c.split == split]


if __name__ == "__main__":
    cases = load_golden(sys.argv[1])
    from collections import Counter
    print(f"{len(cases)} cases OK")
    print("split  :", dict(Counter(c.split for c in cases)))
    print("stratum:", dict(Counter((c.stratum, c.split) for c in cases)))
    print("lang   :", dict(Counter(c.lang for c in cases)))
    print("status :", dict(Counter(c.status for c in cases)))
    for c in cases:
        for e in c.evidence:
            if len(e.spans) > 1:
                print(f"  note {c.id}: evidence matches {len(e.spans)} spans ({e.label[:50]})")
