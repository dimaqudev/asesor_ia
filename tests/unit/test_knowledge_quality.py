"""Data quality of knowledge.db built from the REAL corpus (SPEC-company-db, Testing).

The database is built into a temporary folder, so these tests never depend on (or touch) data/knowledge.db. They
skip when the parsed corpus is missing (fresh checkout or worktree without ASESORIA_CORPUS_DIR).
"""
from __future__ import annotations

import sqlite3

import pytest

from common.paths import PARSED
from knowledge.build import build

pytestmark = pytest.mark.skipif(not (PARSED / "manifest.json").exists(),
                                reason="no parsed corpus (set ASESORIA_CORPUS_DIR or run ingestion.parse)")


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
