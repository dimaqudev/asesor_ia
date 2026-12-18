"""Rule-based query understanding -> set of allowed documents (an *exclusion* filter, never an inclusion one).

Only removes documents the query clearly rules out:
  * names a company/ETF  -> drop documents of OTHER tickers (policies and education guides stay)
  * says annual/10-K or quarterly/10-Q -> drop the other filing type for the named tickers
  * says a fiscal year -> keep that year's filing; otherwise, when a filing type is named, keep the latest
    (an advisor asking about "the annual report" means the current one)
Rules are deliberately conservative: a wrong exclusion is unrecoverable, a missing one only costs ranking.
"""
from __future__ import annotations

import re
import unicodedata

ALIASES = {
    "AAPL": ["apple", "aapl", "iphone"], "MSFT": ["microsoft", "msft", "azure"],
    "NVDA": ["nvidia", "nvda"], "AGG": ["agg"], "IEF": ["ief"], "TLT": ["tlt"], "LQD": ["lqd"], "IVV": ["ivv"],
}
ANNUAL = re.compile(r"\b(10-?k|anual|annual|memoria anual|reporte anual|informe anual)\b")
QUARTER = re.compile(r"\b(10-?q|trimestral|trimestre|quarterly|quarter)\b")
YEAR = re.compile(r"\b(?:fy|fiscal|ano fiscal|año fiscal|ejercicio)?\s*(20[12]\d)\b")


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s.lower())
    return "".join(c for c in s if not unicodedata.combining(c))


def allowed_docs(query: str, docs: dict[str, dict]) -> tuple[list[str] | None, dict]:
    """docs: doc_id -> metadata. Returns (allowed doc ids or None for 'no filter', explanation)."""
    q = _norm(query)
    tickers = [t for t, names in ALIASES.items() if any(re.search(rf"\b{n}\b", q) for n in names)]
    if not tickers:
        return None, {}
    want = "10-K" if ANNUAL.search(q) else "10-Q" if QUARTER.search(q) else None
    years = YEAR.findall(q)
    allowed = []
    for doc_id, m in docs.items():
        t = m.get("ticker")
        if t is None:
            allowed.append(doc_id)          # policies / education: never excluded
        elif t in tickers and (want is None or m.get("doc_type") in (want, "etf_factsheet")):
            allowed.append(doc_id)
    if want:
        keep = []
        for doc_id in allowed:
            m = docs[doc_id]
            if m.get("doc_type") != want:
                keep.append(doc_id)
                continue
            same = [d for d in allowed if docs[d].get("ticker") == m["ticker"] and docs[d].get("doc_type") == want]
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
