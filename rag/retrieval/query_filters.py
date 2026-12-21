"""Document filters: explicit ones passed by the agent, and rule-based ones inferred from the query text.

Both only ever exclude. Explicit `Filters` win: when the agent passes any, the rules below are not applied.

Explicit filters (all conditions must hold, so adding one can never bring a document back, RT-4):
  ticker        drop documents of OTHER tickers; documents without a ticker (policies, education guides) stay
  doc_type      strict: only documents of that type
  latest        drop filings that are not the most recent one of their (ticker, doc_type); other documents stay
  section_kind  strict, per chunk: only chunks of that section kind (see rag/ingestion/sections.py)

Rule-based filter (config `metadata_filter`). Only removes documents the query clearly rules out:
  * names a company/ETF  -> drop documents of OTHER tickers (policies and education guides stay)
  * says annual/10-K/20-F or quarterly/10-Q -> drop the other filing type for the named tickers
  * says a fiscal year -> keep that year's filing; otherwise, when a filing type is named, keep the latest
    (an advisor asking about "the annual report" means the current one)
Rules are deliberately conservative: a wrong exclusion is unrecoverable, a missing one only costs ranking.
"""
from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

ALIASES = {
    "AAPL": ["apple", "aapl", "iphone"], "MSFT": ["microsoft", "msft", "azure"],
    "NVDA": ["nvidia", "nvda"], "AGG": ["agg"], "IEF": ["ief"], "TLT": ["tlt"], "LQD": ["lqd"], "IVV": ["ivv"],
    "BAP": ["credicorp", "bap"],
}
FILING_TYPES = ("10-K", "10-Q", "20-F")
ANNUAL = re.compile(r"\b(10-?k|20-?f|anual|annual|memoria anual|reporte anual|informe anual)\b")
QUARTER = re.compile(r"\b(10-?q|trimestral|trimestre|quarterly|quarter)\b")
YEAR = re.compile(r"\b(?:fy|fiscal|ano fiscal|año fiscal|ejercicio)?\s*(20[12]\d)\b")


@dataclass(frozen=True)
class Filters:
    ticker: str | None = None
    doc_type: str | None = None
    section_kind: str | None = None
    latest: bool = False

    def __bool__(self) -> bool:
        return bool(self.ticker or self.doc_type or self.section_kind or self.latest)


def apply_filters(f: Filters, docs: dict[str, dict]) -> list[str]:
    """Document ids that survive the document-level filters (`section_kind` is applied per chunk)."""
    newest: dict[tuple, str] = {}
    for m in docs.values():
        if m.get("doc_type") in FILING_TYPES:
            key = (m.get("ticker"), m["doc_type"])
            newest[key] = max(newest.get(key, ""), m["period_end"])

    def keep(m: dict) -> bool:
        if f.ticker and m.get("ticker") not in (None, f.ticker.upper()):
            return False
        if f.doc_type and m.get("doc_type") != f.doc_type:
            return False
        return not (f.latest and m.get("doc_type") in FILING_TYPES
                    and m["period_end"] != newest[(m.get("ticker"), m["doc_type"])])

    return [doc_id for doc_id, m in docs.items() if keep(m)]


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s.lower())
    return "".join(c for c in s if not unicodedata.combining(c))


def allowed_docs(query: str, docs: dict[str, dict]) -> tuple[list[str] | None, dict]:
    """docs: doc_id -> metadata. Returns (allowed doc ids or None for 'no filter', explanation)."""
    q = _norm(query)
    tickers = [t for t, names in ALIASES.items() if any(re.search(rf"\b{n}\b", q) for n in names)]
    if not tickers:
        return None, {}
    # a foreign issuer's annual report is the 20-F, so "annual" must not exclude it
    want = ("10-K", "20-F") if ANNUAL.search(q) else ("10-Q",) if QUARTER.search(q) else None
    years = YEAR.findall(q)
    allowed = []
    for doc_id, m in docs.items():
        t = m.get("ticker")
        if t is None:
            allowed.append(doc_id)          # policies / education: never excluded
        elif t in tickers and (want is None or m.get("doc_type") in (*want, "etf_factsheet")):
            allowed.append(doc_id)
    if want:
        keep = []
        for doc_id in allowed:
            m = docs[doc_id]
            if m.get("doc_type") not in want:
                keep.append(doc_id)
                continue
            same = [d for d in allowed if docs[d].get("ticker") == m["ticker"]
                    and docs[d].get("doc_type") == m["doc_type"]]
            if years:
                # fiscal years end in the stated year (AAPL Sep, MSFT Jun) or the following January (NVDA)
                ok = any(m["period_end"].startswith(y) or m["period_end"].startswith(f"{int(y) + 1}-01")
                         for y in years)
            else:
                ok = m["period_end"] == max(docs[d]["period_end"] for d in same)
            if ok:
                keep.append(doc_id)
        allowed = keep
    return allowed, {"tickers": tickers, "doc_type": want, "years": years}
