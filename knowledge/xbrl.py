"""SEC XBRL `companyfacts` -> normalised financial facts for knowledge.db. See docs/specs/SPEC-company-db.md.

Why XBRL: the SEC publishes the financial statements already structured, each value tagged with the accession of
the filing that reported it. Numbers therefore come from the issuer's own filing, never from an LLM or a regex
over a PDF table (CD-1), and every row carries its accession (CD-2).

Two halves, kept apart so the second is pure and testable without network:
  download   one GET per company to data.sec.gov, saved to <corpus>/raw/xbrl/CIK##########.json with its sha256
             in raw/xbrl/manifest.json. Cached files are reused: re-running never calls the SEC again.
  normalise  companyfacts JSON + config/xbrl_metrics.yaml -> FactRow list:
             - duration from the days between start and end (≈ 90 -> Q, ≈ 365 -> FY, else YTD; no start -> instant);
             - duplicate facts (the same period reported again as a comparative in later filings): the last
               `filed` wins, so a restated value replaces the original;
             - missing discrete quarters derived from the year-to-date chain of the same concept
               (Q4 = FY - 9M, Q3 = 9M - 6M, Q2 = 6M - Q1), marked derived=1. See `_derive_quarters` for the
               cases where subtracting would be wrong (EPS, stock splits, restatements);
             - per metric and period, the first concept of the configured list that has data wins, and a
               reported quarter always beats a derived one;
             - the unit must be in the company's reporting currency (BAP: PEN). There is no FX conversion.
             The fiscal year and quarter of each fact are computed from its own end date and the company's fiscal
             year end: companyfacts' `fy`/`fp` describe the FILING (a FY2026 10-K also carries FY2025 numbers).

Run:  uv run python -m knowledge.xbrl download        (network: 4 requests, 0.2 s apart, SEC_USER_AGENT)
"""
from __future__ import annotations

import argparse
import json
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import yaml

from common.hashing import sha256_bytes
from common.paths import CONFIG, RAW

XBRL_DIR = RAW / "xbrl"
METRICS_YAML = CONFIG / "xbrl_metrics.yaml"
CORPUS_YAML = CONFIG / "corpus.yaml"
COMPANYFACTS_URL = "https://data.sec.gov/api/xbrl/companyfacts/CIK{cik:010d}.json"
SEC_PAUSE_S = 0.2                      # SEC fair access: well below 10 requests/s

# Forms whose facts we trust as "the" annual/quarterly numbers (amendments included: they restate).
FORMS = frozenset({"10-K", "10-K/A", "10-Q", "10-Q/A", "20-F", "20-F/A", "40-F"})
Q_DAYS = (80, 100)                     # 13-week quarters are 90/91 days; 14-week quarters 97/98
FY_DAYS = (350, 380)                   # 52/53-week years: 363/370 days
QUARTER = 365.25 / 4
FYE_TOLERANCE = timedelta(days=7)      # 52/53-week calendars end within a week of the nominal date
SPLIT_RATIO = 1.3                      # share counts further apart than this are on different split bases


# ------------------------------------------------------------------------------------------- download (network)
def user_agent() -> str:
    """SEC_USER_AGENT from settings, else the same generic default rag.ingestion.download uses."""
    from common.settings import get_settings
    from rag.ingestion.download import DEFAULT_UA

    return get_settings().sec_user_agent or DEFAULT_UA


def stock_ciks(corpus_yaml: Path = CORPUS_YAML) -> dict[str, int]:
    cfg = yaml.safe_load(corpus_yaml.read_text(encoding="utf-8"))
    return {f["ticker"]: int(f["cik"]) for f in cfg["sec"]["filings"]}


def facts_path(cik: int, xbrl_dir: Path = XBRL_DIR) -> Path:
    return xbrl_dir / f"CIK{cik:010d}.json"


def load_xbrl_manifest(xbrl_dir: Path = XBRL_DIR) -> dict[str, dict]:
    path = xbrl_dir / "manifest.json"
    return json.loads(path.read_text(encoding="utf-8"))["companies"] if path.exists() else {}


def download(tickers: dict[str, int] | None = None, xbrl_dir: Path = XBRL_DIR, refresh: bool = False,
             get: Callable[[str], bytes] | None = None, sleep: Callable[[float], None] = time.sleep) -> dict:
    """Fetch companyfacts for each (ticker -> CIK) not cached yet; return the manifest entries.

    `get(url) -> bytes` is injectable for tests; by default it is an httpx GET with the SEC User-Agent.
    """
    tickers = tickers if tickers is not None else stock_ciks()
    xbrl_dir.mkdir(parents=True, exist_ok=True)
    manifest = load_xbrl_manifest(xbrl_dir)
    client = None
    if get is None:
        import httpx

        client = httpx.Client(headers={"User-Agent": user_agent(), "Accept-Encoding": "gzip, deflate"},
                              follow_redirects=True, timeout=60)

        def get(url: str) -> bytes:
            resp = client.get(url)
            resp.raise_for_status()
            return resp.content
    try:
        first = True
        for ticker, cik in tickers.items():
            path = facts_path(cik, xbrl_dir)
            entry = manifest.get(ticker)
            if not refresh and entry and path.exists() and sha256_bytes(path.read_bytes()) == entry["sha256"]:
                continue
            if not first:
                sleep(SEC_PAUSE_S)
            first = False
            url = COMPANYFACTS_URL.format(cik=cik)
            data = get(url)
            json.loads(data)  # fail loudly on an HTML error page instead of caching it
            path.write_bytes(data)
            manifest[ticker] = {"cik": cik, "file": path.name, "url": url, "sha256": sha256_bytes(data),
                                "bytes": len(data), "downloaded_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")}
            print(f"  {ticker:<5} {len(data):>10,} bytes  {path.name}")
    finally:
        if client is not None:
            client.close()
    (xbrl_dir / "manifest.json").write_text(json.dumps({"companies": manifest}, indent=2, sort_keys=True),
                                            encoding="utf-8")
    return manifest


# ------------------------------------------------------------------------------------------- fiscal calendar
def _fye(year: int, fiscal_year_end: str) -> date:
    month, day = (int(x) for x in fiscal_year_end.split("-"))
    return date(year, month, day)


def fiscal_year_of(d: date, fiscal_year_end: str) -> int:
    """Fiscal year = calendar year in which that fiscal year ends (AAPL FY2026 ends 2026-09-26, NVDA FY2026 ends
    2026-01-25). A date up to a week after the nominal year end still belongs to that year (52/53-week years)."""
    year = d.year - 1
    while d > _fye(year, fiscal_year_end) + FYE_TOLERANCE:
        year += 1
    return year


def fiscal_quarter_of(d: date, fiscal_year_end: str) -> tuple[int, int | None]:
    """(fiscal_year, quarter 1..4) of a period END date; quarter is None when d is not near a quarter end."""
    fy = fiscal_year_of(d, fiscal_year_end)
    days = (d - _fye(fy - 1, fiscal_year_end)).days
    q = max(1, min(4, round(days / QUARTER)))
    return fy, (q if abs(days - q * QUARTER) <= 12 else None)


def duration_of(start: str | None, end: str) -> str:
    if not start:
        return "instant"
    days = (date.fromisoformat(end) - date.fromisoformat(start)).days
    if Q_DAYS[0] <= days <= Q_DAYS[1]:
        return "Q"
    if FY_DAYS[0] <= days <= FY_DAYS[1]:
        return "FY"
    return "YTD"


# ------------------------------------------------------------------------------------------- normalisation (pure)
@dataclass(frozen=True)
class FactRow:
    ticker: str
    metric: str
    concept: str          # "us-gaap:Revenues"
    value: float
    unit: str             # USD | USD/shares | PEN | PEN/shares | shares
    currency: str | None  # USD | PEN (None for share counts)
    period_start: str | None
    period_end: str
    duration: str         # Q | FY | YTD | instant
    fiscal_year: int
    fiscal_period: str    # Q1..Q4 | FY | YTD6 | YTD9; instants: Q1..Q4 (Q4 = fiscal year end)
    form: str
    accession: str
    filed: str
    derived: int = 0
    derived_from: str | None = None   # "FY 0000320193-26-000026 - 9M 0000320193-26-000020"
    estimated: int = 0                # 1: an approximation, not an exact figure (derived EPS)
    basis_shares: float | None = None # per-share metrics: weighted shares of the same filing and period (split basis)
    source: str = "xbrl"


def load_metrics(path: Path = METRICS_YAML) -> dict:
    return yaml.safe_load(path.read_text(encoding="utf-8"))


def _units_for(kind: str, currency: str) -> tuple[str, ...]:
    return {"currency": (currency,), "per_share": (f"{currency}/shares",), "shares": ("shares",)}[kind]


def _raw_facts(companyfacts: dict, concept: str, units: Iterable[str]) -> list[tuple[str, dict]]:
    taxonomy, name = concept.split(":", 1)
    node = companyfacts.get("facts", {}).get(taxonomy, {}).get(name)
    if not node:
        return []
    return [(unit, f) for unit in units for f in node.get("units", {}).get(unit, [])]


def _dedupe(facts: list[tuple[str, dict]]) -> dict[tuple, tuple[str, dict]]:
    """(start, end) -> the fact of the latest filing (ties: highest accession), annual/quarterly forms only."""
    best: dict[tuple, tuple[str, dict]] = {}
    for unit, f in facts:
        if f.get("form") not in FORMS or "end" not in f or f.get("val") is None:
            continue
        key = (f.get("start"), f["end"])
        cur = best.get(key)
        if cur is None or (f.get("filed", ""), f.get("accn", "")) > (cur[1].get("filed", ""), cur[1].get("accn", "")):
            best[key] = (unit, f)
    return best


def _row(ticker: str, metric: str, concept: str, unit: str, f: dict, currency: str | None,
         fiscal_year_end: str) -> FactRow | None:
    start, end = f.get("start"), f["end"]
    duration = duration_of(start, end)
    fy, q = fiscal_quarter_of(date.fromisoformat(end), fiscal_year_end)
    if duration == "FY":
        if q != 4:
            return None       # a trailing-twelve-months window, not a fiscal year
        period = "FY"
    elif duration in ("Q", "instant"):
        if q is None:
            return None       # a period that does not end at a fiscal quarter end (cover-page dates, stubs)
        period = f"Q{q}"
    else:  # YTD: label by how many quarters it covers
        n = round((date.fromisoformat(end) - date.fromisoformat(start)).days / QUARTER)
        if n not in (2, 3) or n != q:
            return None
        period = f"YTD{n * 3}"
    return FactRow(ticker=ticker, metric=metric, concept=concept, value=float(f["val"]), unit=unit,
                   currency=currency, period_start=start, period_end=end, duration=duration, fiscal_year=fy,
                   fiscal_period=period, form=f.get("form", ""), accession=f.get("accn", ""),
                   filed=f.get("filed", ""))


def same_split_basis(a: float | None, b: float | None) -> bool:
    """Two per-share figures are comparable only if their share counts are on the same split basis. Buybacks move
    the count a few percent; a split multiplies it. Unknown share counts are not comparable."""
    return bool(a and b) and max(a, b) / min(a, b) <= SPLIT_RATIO


def _restated(facts: list[tuple[str, dict]], latest: dict[tuple, tuple[str, dict]]) -> set[tuple]:
    """Periods whose latest value differs from the one first reported (accounting change, split, correction)."""
    first: dict[tuple, dict] = {}
    for _, f in facts:
        key = (f.get("start"), f.get("end"))
        if key in latest and (key not in first or f.get("filed", "") < first[key].get("filed", "")):
            first[key] = f
    return {k for k, f in first.items() if abs(f["val"] - latest[k][1]["val"]) > 1e-3 * abs(latest[k][1]["val"])}


def _derive_quarters(rows: list[FactRow], unit_kind: str, restated: set[tuple],
                     income: dict[tuple, FactRow] | None = None, shares: dict[tuple, float] | None = None,
                     non_negative: bool = False) -> list[FactRow]:
    """Discrete quarters missing from the filings, from the cumulative chain of ONE concept sharing a start date:
    Q1 (3M) -> YTD6 -> YTD9 -> FY. Q(k) = cum(k) - cum(k-1), only where no reported Q ends on that date.

    Both ends of the subtraction must be on the same basis, otherwise the quarter is left EMPTY:
      amounts            skipped when only one of the two values was restated by a later filing;
      dividend per share skipped across a stock split (later filings restate the year but not always the 9M);
      EPS                never subtracted: each EPS divides by its own average share count, so EPS does not add up
                         across quarters. With `income` (cumulative net income by period) it is ESTIMATED as
                         derived net income / implied average shares of the quarter, marked estimated=1;
                         `shares` are the average counts printed for exactly those periods.
    `non_negative` metrics (revenue, dividends, buybacks) are also left empty when the result is below zero: the
    filer tagged the wrong period (NVDA's FY2016 10-K tags a yearly dividend lower than its own 9M).
    """
    reported_q = {r.period_end for r in rows if r.duration == "Q"}
    labels = {1: "Q1", 2: "6M", 3: "9M", 4: "FY"}
    out = []
    for chain in _cumulative_chains(rows).values():
        for k in (2, 3, 4):
            cum, prev = chain.get(k), chain.get(k - 1)
            if cum is None or prev is None or cum.period_end in reported_q:
                continue
            if not _same_basis(cum, prev, unit_kind, restated):
                continue
            origin = f"{labels[k]} {cum.accession} - {labels[k - 1]} {prev.accession}"
            start = (date.fromisoformat(prev.period_end) + timedelta(days=1)).isoformat()
            quarter = replace(cum, period_start=start, duration="Q", fiscal_period=f"Q{k}", derived=1,
                              derived_from=origin)
            if income is None:
                value = round(cum.value - prev.value, 4)
                if value >= 0 or not non_negative:
                    out.append(replace(quarter, value=value))
                continue
            eps = _estimated_eps(quarter, cum, prev, income, shares or {}, origin)
            if eps is not None:
                out.append(eps)
    return out


def _cumulative_chains(rows: list[FactRow]) -> dict[str, dict[int, FactRow]]:
    """start date -> {1: Q1, 2: YTD6, 3: YTD9, 4: FY} of the rows that share it."""
    by_start: dict[str, dict[int, FactRow]] = {}
    for r in rows:
        k = {"Q1": 1, "YTD6": 2, "YTD9": 3, "FY": 4}.get(r.fiscal_period)
        if k is not None and r.period_start:
            by_start.setdefault(r.period_start, {})[k] = r
    return by_start


def _same_basis(cum: FactRow, prev: FactRow, unit_kind: str, restated: set[tuple]) -> bool:
    """Whether cum - prev compares like with like (see _derive_quarters)."""
    if unit_kind == "per_share":
        return same_split_basis(cum.basis_shares, prev.basis_shares)
    return ((cum.period_start, cum.period_end) in restated) == ((prev.period_start, prev.period_end) in restated)


def _estimated_eps(quarter: FactRow, cum: FactRow, prev: FactRow, income: dict[tuple, FactRow],
                   shares: dict[tuple, float], origin: str) -> FactRow | None:
    """Quarter EPS = derived net income / implied average shares of the quarter, or None when it cannot be
    estimated on one split basis."""
    ni = [income.get((r.period_start, r.period_end)) for r in (cum, prev)]
    avg = [shares.get((r.period_start, r.period_end, r.accession)) for r in (cum, prev)]
    if None in ni or None in avg:
        return None
    days = [_days(r) for r in (cum, prev)]
    implied = (avg[0] * days[0] - avg[1] * days[1]) / (days[0] - days[1])
    if not same_split_basis(implied, avg[0]):
        return None
    return replace(quarter, value=round((ni[0].value - ni[1].value) / implied, 2), estimated=1,
                   basis_shares=implied, derived_from=f"net income / average shares, {origin}")


def _days(r: FactRow) -> int:
    return (date.fromisoformat(r.period_end) - date.fromisoformat(r.period_start)).days + 1


def _concepts(spec: dict) -> list[str]:
    return [f"{taxonomy}:{name}" for taxonomy, names in spec.items() for name in names]


def _share_counts(companyfacts: dict, spec: dict) -> dict[tuple, float]:
    """(start, end, accession) -> weighted average shares, as printed in that filing."""
    return {(f.get("start"), f["end"], f["accn"]): f["val"]
            for concept in _concepts(spec) for _, f in _raw_facts(companyfacts, concept, ("shares",))}


def normalise(companyfacts: dict, ticker: str, currency: str, fiscal_year_end: str,
              metrics: dict) -> list[FactRow]:
    """All configured metrics for one company, at most one row per (metric, period_end, duration)."""
    def reported(metric: str, concept: str) -> tuple[list[FactRow], set[tuple]]:
        spec = metrics["metrics"][metric]
        facts = [x for x in _raw_facts(companyfacts, concept, _units_for(spec["unit"], currency))
                 if x[1].get("form") in FORMS]
        latest = _dedupe(facts)
        rows = [_row(ticker, metric, concept, unit, f, None if spec["unit"] == "shares" else currency,
                     fiscal_year_end) for unit, f in latest.values()]
        instant = spec["period"] == "instant"
        return [r for r in rows if r and (r.duration == "instant") == instant], _restated(facts, latest)

    out: list[FactRow] = []
    for metric, spec in metrics["metrics"].items():
        shares = _share_counts(companyfacts, metrics["share_counts"][spec["share_count"]]) \
            if "share_count" in spec else {}
        # one filing states every figure on one split basis: any of its counts locates a period it has no count for
        by_filing = {accession: n for (_, _, accession), n in sorted(shares.items(), key=lambda kv: kv[0][1])}
        found: list[FactRow] = []
        derived: list[FactRow] = []
        for concept in _concepts(spec["concepts"]):
            rows, restated = reported(metric, concept)
            rows = [replace(r, basis_shares=shares.get((r.period_start, r.period_end, r.accession),
                                                       by_filing.get(r.accession))) for r in rows]
            found += rows
            if spec["period"] == "instant":
                continue
            if "numerator" not in spec:
                derived += _derive_quarters(rows, spec["unit"], restated,
                                            non_negative=spec.get("non_negative", False))
                continue
            for income_concept in _concepts(metrics["metrics"][spec["numerator"]]["concepts"]):
                income, income_restated = reported(spec["numerator"], income_concept)
                by_period = {(r.period_start, r.period_end): r for r in income
                             if (r.period_start, r.period_end) not in income_restated}
                derived += _derive_quarters(rows, spec["unit"], restated, by_period, shares)
        chosen: dict[tuple[str, str], FactRow] = {}
        for r in found + derived:      # reported first, then concept order
            chosen.setdefault((r.period_end, r.fiscal_period if r.duration == "YTD" else r.duration), r)
        out.extend(chosen.values())
    out.sort(key=lambda r: (r.metric, r.period_end, r.duration, r.fiscal_period))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m knowledge.xbrl", description="SEC companyfacts cache.")
    sub = ap.add_subparsers(dest="cmd", required=True)
    dl = sub.add_parser("download", help="fetch companyfacts JSON not cached yet into <corpus>/raw/xbrl/")
    dl.add_argument("--refresh", action="store_true", help="download again even if cached")
    args = ap.parse_args(argv)
    if args.cmd == "download":
        manifest = download(refresh=args.refresh)
        print(f"{len(manifest)} companies cached in {XBRL_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
