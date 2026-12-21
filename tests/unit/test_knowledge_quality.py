"""Data quality of knowledge.db built from the REAL corpus (SPEC-company-db, Testing).

The database is built into a temporary folder, so these tests never depend on (or touch) data/knowledge.db. They
skip when the parsed corpus is missing (fresh checkout or worktree without ASESORIA_CORPUS_DIR).
"""
from __future__ import annotations

import re
import sqlite3

import pytest
import yaml

from common.paths import CONFIG, PARSED
from knowledge.build import _number_in, build, load_parsed
from knowledge.xbrl import XBRL_DIR, load_metrics

pytestmark = pytest.mark.skipif(not (PARSED / "manifest.json").exists(),
                                reason="no parsed corpus (set ASESORIA_CORPUS_DIR or run rag.ingestion.parse)")


@pytest.fixture(scope="module")
def db_path(tmp_path_factory):
    path = tmp_path_factory.mktemp("knowledge") / "knowledge.db"
    result = build(path)
    assert result.status == "built" and result.seconds < 30
    assert build(path).status == "up_to_date"
    return path


@pytest.fixture(scope="module")
def con(db_path):
    con = sqlite3.connect(f"file:{db_path.as_posix()}?mode=ro", uri=True)
    yield con
    con.close()


def test_integrity(con):
    assert con.execute("PRAGMA foreign_key_check").fetchall() == []
    assert con.execute("PRAGMA integrity_check").fetchone() == ("ok",)


def test_risk_factors_of_the_latest_10k_match_the_catalog(con):
    rows = con.execute("SELECT r.ticker, COUNT(*), SUM(r.status IN ('new', 'kept')) FROM risk_factors r "
                       "JOIN documents d USING (doc_id) WHERE d.doc_type = '10-K' AND d.is_latest GROUP BY 1")
    assert {t: (n, diffed) for t, n, diffed in rows} == {"AAPL": (28, 28), "MSFT": (8, 8), "NVDA": (27, 27)}


def test_kept_and_removed_add_up_to_the_previous_10k(con):
    for (ticker,) in con.execute("SELECT ticker FROM companies WHERE xbrl_taxonomy = 'us-gaap'").fetchall():
        previous, removed = con.execute(
            "SELECT COUNT(*), SUM(status = 'removed') FROM risk_factors r JOIN documents d USING (doc_id) "
            "WHERE d.doc_type = '10-K' AND NOT d.is_latest AND r.ticker = ?", (ticker,)).fetchone()
        matched = con.execute("SELECT COUNT(DISTINCT matched_risk_id) FROM risk_factors WHERE ticker = ?",
                              (ticker,)).fetchone()[0]
        assert matched + removed == previous, ticker


def test_latest_filings(con):
    assert set(con.execute("SELECT doc_id, fiscal_year, fiscal_period FROM v_company_latest_docs")) == {
        ("AAPL_10-K_2026-09-26", 2026, "FY"), ("AAPL_10-Q_2026-06-27", 2026, "Q3"),
        ("MSFT_10-K_2026-06-30", 2026, "FY"), ("MSFT_10-Q_2026-09-30", 2027, "Q1"),
        ("NVDA_10-K_2026-01-25", 2026, "FY"), ("NVDA_10-Q_2026-10-25", 2027, "Q3"),
        ("BAP_20-F_2025-12-31", 2025, "FY")}


# ------------------------------------------------------------------ fundamentals (need the XBRL cache)
needs_xbrl = pytest.mark.skipif(not (XBRL_DIR / "manifest.json").exists(),
                                reason="no XBRL cache (run knowledge.xbrl download)")
US_STOCKS = ("AAPL", "MSFT", "NVDA")
CORE = load_metrics()["core"]


def facts(con, ticker: str, annual: bool) -> dict[tuple, dict[str, tuple[float, int]]]:
    """{(fiscal_year, fiscal_period): {metric: (value, estimated)}}, newest first. Balances count at period end."""
    where = "(duration = 'FY' OR (duration = 'instant' AND fiscal_period = 'Q4'))" if annual else \
        "duration IN ('Q', 'instant')"
    out: dict[tuple, dict] = {}
    for fy, fp, metric, value, estimated in con.execute(
            f"SELECT fiscal_year, fiscal_period, metric, value, estimated FROM financial_facts WHERE ticker = ? "
            f"AND {where} ORDER BY period_end DESC", (ticker,)):
        out.setdefault((fy, "FY" if annual else fp), {})[metric] = (value, estimated)
    return out


@needs_xbrl
@pytest.mark.parametrize("ticker", US_STOCKS)
@pytest.mark.parametrize("annual", [True, False])
def test_core_metrics_cover_the_last_two_years_and_quarters(con, ticker, annual):
    assert len(CORE) == 6
    latest = dict(list(facts(con, ticker, annual).items())[:2])
    missing = [(period, m) for period, row in latest.items() for m in CORE if m not in row]
    assert len(latest) == 2 and missing == []


@needs_xbrl
def test_the_only_estimated_core_figures_are_q4_eps(con):
    """Nobody files a discrete Q4 EPS any more, so this core figure is an estimate and must say so."""
    estimated = {(t, p, m) for t in US_STOCKS for p, row in list(facts(con, t, False).items())[:2]
                 for m in CORE if row[m][1]}
    assert estimated == {("AAPL", (2026, "Q4"), "eps_diluted"), ("MSFT", (2026, "Q4"), "eps_diluted")}
    assert con.execute("SELECT COUNT(*) FROM financial_facts WHERE estimated AND NOT (derived AND metric LIKE 'eps%')"
                       ).fetchone() == (0,)
    assert con.execute("SELECT COUNT(*) FROM financial_facts WHERE derived AND metric LIKE 'eps%' AND NOT estimated"
                       ).fetchone() == (0,)


@needs_xbrl
def test_quarterly_eps_of_a_split_year_is_left_empty(con):
    """NVDA split 10:1 in June 2024: FY2023 was restated by later filings, its nine months were not."""
    assert con.execute("SELECT COUNT(*) FROM financial_facts WHERE ticker = 'NVDA' AND fiscal_year = 2023 "
                       "AND fiscal_period = 'Q4' AND unit = 'USD/shares'").fetchone() == (0,)
    assert con.execute("SELECT eps_diluted_yoy FROM v_fundamentals_fy WHERE ticker = 'NVDA' AND fiscal_year = 2023"
                       ).fetchone() == (None,)


@needs_xbrl
def test_bap_fy2024_is_in_pen_and_there_is_nothing_newer(con):
    row = facts(con, "BAP", True)[2024, "FY"]
    assert {m: row[m][0] for m in ("revenue", "net_income", "eps_diluted", "total_assets", "total_equity")} == {
        "revenue": 27472e6, "net_income": 5501254e3, "eps_diluted": 69.09, "total_assets": 256088940e3,
        "total_equity": 34346451e3}
    assert con.execute("SELECT DISTINCT currency FROM financial_facts WHERE ticker = 'BAP'").fetchall() == [("PEN",)]
    newest = con.execute("SELECT MAX(period_end) FROM financial_facts WHERE ticker = 'BAP'").fetchone()
    assert newest == ("2024-12-31",)


@needs_xbrl
@pytest.mark.parametrize("ticker", US_STOCKS)
@pytest.mark.parametrize("metric", ["revenue", "net_income"])
def test_latest_annual_figures_appear_literally_in_the_10k(con, ticker, metric):
    value, fiscal_year = con.execute("SELECT value, fiscal_year FROM financial_facts WHERE ticker = ? AND metric = ? "
                                     "AND duration = 'FY' ORDER BY period_end DESC", (ticker, metric)).fetchone()
    doc_id, doc_year = con.execute("SELECT doc_id, fiscal_year FROM v_company_latest_docs WHERE ticker = ? "
                                   "AND doc_type = '10-K'", (ticker,)).fetchone()
    assert fiscal_year == doc_year
    printed = rf"(?<![\d,]){value / 1e6:,.0f}(?![\d,])"          # the whole number, not part of a longer one
    assert re.search(printed, load_parsed(PARSED, doc_id).text), printed


# ------------------------------------------------------------------ ETF facts
def test_every_curated_etf_quote_is_literal_and_contains_its_number(con):
    """Vacuous while config/etf_facts.yaml is empty; it guards every entry added later."""
    entries = yaml.safe_load((CONFIG / "etf_facts.yaml").read_text(encoding="utf-8"))["facts"]
    for e in entries:
        assert e["quote"] in load_parsed(PARSED, e["doc_id"]).text, e
        assert e.get("value_num") is None or _number_in(e["value_num"], e["quote"]), e
    assert con.execute("SELECT COUNT(*) FROM etf_facts").fetchone() == (len(entries),)
