"""knowledge/repo.py on the REAL corpus: the acceptance queries of SPEC-company-db and the latency budget."""
from __future__ import annotations

import time

import pytest

from common.paths import PARSED
from knowledge.build import build
from knowledge.repo import KnowledgeRepo
from knowledge.xbrl import XBRL_DIR

pytestmark = pytest.mark.skipif(
    not (PARSED / "manifest.json").exists() or not (XBRL_DIR / "manifest.json").exists(),
    reason="no parsed corpus or XBRL cache (set ASESORIA_CORPUS_DIR, or run rag.ingestion.parse and knowledge.xbrl)")


@pytest.fixture(scope="module")
def repo(tmp_path_factory) -> KnowledgeRepo:
    path = tmp_path_factory.mktemp("repo") / "knowledge.db"
    build(path)
    return KnowledgeRepo(path)


def test_ficha_aapl(repo):
    f = repo.ficha("AAPL")
    assert {r.metric for r in f.anual.rows} == {"revenue", "net_income", "eps_diluted", "operating_income"}
    assert all(r.yoy is not None and r.cites for t in (f.anual, f.trimestral) for r in t.rows)
    assert (f.anual.rows[0].value, f.stale, len(f.top_risks)) == (478834e6, False, 5)
    assert all(c.accession for c in f.citations)


def test_bap_is_stale_and_in_pen(repo):
    t = repo.fundamentales("BAP", ["revenue"], "anual", 2)
    assert [(r.fiscal_year, r.currency) for r in t.rows] == [(2024, "PEN"), (2023, "PEN")]
    assert t.stale and "FY2025" in t.stale_note
    assert {c.accession for c in t.citations} == {"0001140361-25-015768"}


@pytest.mark.parametrize("ticker", ["AAPL", "MSFT", "NVDA"])
def test_us_stocks_are_not_stale(repo, ticker):
    assert not repo.fundamentales(ticker, ["revenue"]).stale


def test_nvda_risks_have_citations(repo):
    risks = repo.riesgos("NVDA")
    assert len(risks) == 27 and all(r.citation.accession == "0001045810-26-000021" for r in risks)
    assert [r.title for r in repo.riesgos("NVDA", solo_nuevos=True)] == [
        "Commercial arrangements expose us to counterparty risks."]


def test_comparison_warns_about_the_fiscal_calendar(repo):
    warnings = repo.comparar(["MSFT", "AAPL"], ["gross_margin", "net_margin"]).warnings
    assert len(warnings) == 1 and "calendarios fiscales distintos" in warnings[0]


def test_every_etf_answers_with_the_rag_fallback_or_with_quotes(repo):
    for ticker in ("AGG", "IEF", "TLT", "LQD", "IVV"):
        etf = repo.etf(ticker)
        assert etf.doc_id == f"{ticker}_factsheet"
        assert all(c.quote for c in etf.citations) if etf.available else "buscar_conocimiento" in etf.note


def test_p95_latency_under_20_ms(repo):
    calls = [lambda: repo.ficha("AAPL"), lambda: repo.fundamentales("MSFT", repo.metrics, "trimestral", 8),
             lambda: repo.comparar(["AAPL", "MSFT", "NVDA", "BAP"], ["revenue", "net_margin"]),
             lambda: repo.riesgos("NVDA"), lambda: repo.etf("TLT"), lambda: repo.company("BAP")]
    for call in calls:
        samples = []
        for _ in range(40):
            t0 = time.perf_counter()
            call()
            samples.append((time.perf_counter() - t0) * 1000)
        samples.sort()
        print(f"p50 {samples[19]:.1f} ms, p95 {samples[37]:.1f} ms")
        assert samples[37] < 20
