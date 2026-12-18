"""Golden set loading: resolve evidence to character spans in the parsed text, validate, split by group.

Run (validation):  uv run python -m evaluation.golden eval/golden/retrieval_v1.yaml
"""
from __future__ import annotations

import hashlib
import re
import sys
from dataclasses import dataclass, field

import yaml

from ingestion.parse import ParsedDoc, load_all_parsed

TEST_FRACTION = 0.3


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


def _canon(s: str) -> str:
    return s.replace("’", "'").replace("‘", "'").replace("“", '"').replace("”", '"')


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
        spans = []
        for doc_id in doc_ids:
            if doc_id not in self.docs:
                raise ValueError(f"unknown doc {doc_id}")
            doc = self.docs[doc_id]
            if "section" in item:
                want = re.sub(r"\s+", " ", _canon(item["section"])).strip()
                for s in doc.sections:
                    if re.sub(r"\s+", " ", _canon(s.title)).strip().startswith(want):
                        spans.append((doc_id, s.start, s.end))
                        break
            else:
                norm, idx = self._norm_doc(doc_id)
                needle = re.sub(r"\s+", " ", _canon(item["quote"])).strip()
                for m in re.finditer(re.escape(needle), norm):
                    spans.append((doc_id, idx[m.start()], idx[m.end() - 1] + 1))
        label = item.get("section") or item.get("quote")
        if not spans:
            raise ValueError(f"evidence not found: {item}")
        return Evidence(spans, label[:80])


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
        cases.append(Case(c["id"], c["q"], c["lang"], c["stratum"], c["group"], answerable,
                          split_for(c["group"]), ev))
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
    for c in cases:
        for e in c.evidence:
            if len(e.spans) > 1:
                print(f"  note {c.id}: evidence matches {len(e.spans)} spans ({e.label[:50]})")
