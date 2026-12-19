"""knowledge/repo.py on a small synthetic database: typed errors, citations, YoY, ratios, warnings, staleness and
the ETF fallback. Behaviour on the real corpus is in test_repo_quality.py."""
from __future__ import annotations

from pathlib import Path

import pytest

from knowledge import build as kb
from knowledge import repo as repo_module
from knowledge.repo import DatabaseMissing, InvalidArgument, InvalidMetric, KnowledgeRepo, NoData, UnknownTicker


def company(ticker: str, **over) -> dict:
    return {"ticker": ticker, "name": ticker.title(), "asset_type": "stock", "asset_class": "renta_variable",
            "currency": "USD", "listing_currency": "USD", "fiscal_year_end": "12-31", "risk_level": 4,
            "risk_basis": "Perfiles §5, nivel 4"} | over


def doc(ticker: str, doc_type: str, year: int, latest: int = 1, **over) -> dict:
    return {"doc_id": f"{ticker}_{doc_type}_{year}", "ticker": ticker, "doc_type": doc_type, "fiscal_year": year,
            "fiscal_period": "FY", "period_end": f"{year}-12-31", "accession": f"{ticker}-{year}", "sha256": "0",
            "url": f"https://sec/{ticker}/{year}", "is_latest": latest} | over


def fact(ticker: str, metric: str, year: int, value: float, period: str = "FY", **over) -> dict:
    end = {"Q1": "03-31", "Q2": "06-30", "Q3": "09-30"}.get(period, "12-31")
    return {"ticker": ticker, "metric": metric, "concept": f"us-gaap:{metric}", "value": value, "unit": "USD",
            "currency": "USD", "period_end": f"{year}-{end}", "duration": "FY" if period == "FY" else "Q",
            "fiscal_year": year, "fiscal_period": period, "form": "10-K", "accession": f"{ticker}-{year}",
            "filed": f"{year + 1}-02-01", "derived": 0, "derived_from": None, "estimated": 0,
            "basis_shares": None} | over


def eps(year: int, value: float, shares: float | None, period: str = "FY", **over) -> dict:
    return fact("ACME", "eps_diluted", year, value, period, unit="USD/shares", basis_shares=shares, **over)


def risk(document: dict, n: int, title: str, status: str, closest: str | None = None) -> tuple[dict, dict]:
    sid = f"{document['doc_id']}#s{n:04d}"
    section = {"section_id": sid, "doc_id": document["doc_id"], "ord": n, "level": 2, "kind": "risk_factor",
               "title": title, "path": title, "start": 0, "end": 900}
    return section, {"risk_id": sid, "ticker": document["ticker"], "doc_id": document["doc_id"], "section_id": sid,
                     "doc_type": document["doc_type"], "fiscal_year": document["fiscal_year"], "ord": n,
                     "title": title, "title_norm": title.lower(), "chars": 900, "status": status,
                     "closest_title": closest, "similarity": 0.8 if closest else None}


@pytest.fixture
def db_path(tmp_path: Path) -> Path:
    acme, foreign = doc("ACME", "10-K", 2025), doc("SOL", "20-F", 2025)
    risks = [risk(acme, 1, "Old risk.", "kept"), risk(acme, 2, "Reworded risk.", "new", "Previous wording."),
             risk(foreign, 1, "Only filing.", "n/a")]
    tables = {
        "companies": [company("ACME"),
                      company("SOL", currency="PEN", fiscal_year_end="06-30"),
                      company("BND", asset_type="etf", asset_class="renta_fija", fiscal_year_end=None),
                      company("FUND", asset_type="etf", asset_class="renta_fija", fiscal_year_end=None)],
        "documents": [acme, foreign,
                      *(doc(t, "etf_factsheet", 2025, doc_id=f"{t}_factsheet") for t in ("BND", "FUND"))],
        "sections": [s for s, _ in risks], "risk_factors": [r for _, r in risks],
        "financial_facts": [
            fact("ACME", "revenue", 2025, 200), fact("ACME", "revenue", 2024, 100), fact("ACME", "revenue", 2023, 80),
            fact("ACME", "net_income", 2025, 50), fact("ACME", "net_income", 2024, -10),
            fact("ACME", "gross_profit", 2025, 120),
            fact("ACME", "total_assets", 2025, 900, "Q4", duration="instant"),
            fact("ACME", "total_assets", 2025, 800, "Q3", duration="instant"),
            eps(2025, 5.0, 10), eps(2024, 40.0, 1), eps(2023, 20.0, 1),
            eps(2025, 1.3, 10, "Q4", derived=1, estimated=1, derived_from="net income / average shares, FY a - 9M b"),
            fact("ACME", "revenue", 2025, 60, "Q4", derived=1, derived_from="FY a - 9M b"),
            fact("SOL", "revenue", 2024, 70, currency="PEN", unit="PEN", form="20-F")],
        "etf_facts": [{"ticker": "FUND", "field": "expense_ratio", "value_num": 0.03, "unit": "%",
                       "doc_id": "FUND_factsheet", "quote": "Expense Ratio 0.03%"}],
    }
    path = tmp_path / "knowledge.db"
    kb._write(path, tables, {"build_hash": "x", "built_at": "t", "schema_version": "1", "sources_json": "{}"})
    return path


@pytest.fixture
def repo(db_path) -> KnowledgeRepo:
    return KnowledgeRepo(db_path)


def values(table, metric: str) -> list[tuple]:
    return [(r.fiscal_year, r.fiscal_period, r.value, r.yoy) for r in table.rows if r.metric == metric]


# ------------------------------------------------------------------ errors
def test_unknown_ticker_everywhere(repo):
    for call in (repo.company, repo.ficha, repo.riesgos, repo.etf, lambda t: repo.fundamentales(t, ["revenue"]),
                 lambda t: repo.comparar(["ACME", t], ["revenue"])):
        with pytest.raises(UnknownTicker, match="TSLA"):
            call("TSLA")


@pytest.mark.parametrize("metric", ["ebitda", "revenue' OR 1=1 --", ""])
def test_invalid_metric_lists_the_valid_ones(repo, metric):
    with pytest.raises(InvalidMetric) as e:
        repo.fundamentales("ACME", ["revenue", metric])
    assert "net_margin" in e.value.valid


def test_ticker_text_is_a_parameter_not_sql(repo):
    with pytest.raises(UnknownTicker):
        repo.company("ACME' OR '1'='1")
    assert repo.company(" acme ").ticker == "ACME"


def test_invalid_arguments(repo):
    for args in (([],), ("revenue",), (["revenue"], "mensual"), (["revenue"], "anual", 0),
                 (["revenue"], "anual", 999)):
        with pytest.raises(InvalidArgument):
            repo.fundamentales("ACME", *args)
    with pytest.raises(InvalidArgument):
        repo.comparar(["ACME", "acme"], ["revenue"])


def test_no_data(repo):
    with pytest.raises(NoData) as e:
        repo.fundamentales("SOL", ["revenue"], "trimestral")
    assert (e.value.metric, e.value.period) == ("revenue", "trimestral")
    for call in (lambda: repo.etf("ACME"), lambda: repo.riesgos("BND"),
                 lambda: repo.comparar(["BND", "FUND"], ["revenue"])):
        with pytest.raises(NoData):
            call()


def test_missing_database(tmp_path):
    with pytest.raises(DatabaseMissing, match="knowledge.build"):
        KnowledgeRepo(tmp_path / "none.db").company("ACME")


# ------------------------------------------------------------------ fundamentals
def test_rows_yoy_citations_and_gaps(repo):
    t = repo.fundamentales("ACME", ["revenue", "net_income"], "anual", 3)
    assert values(t, "revenue") == [(2025, "FY", 200, 1.0), (2024, "FY", 100, 0.25), (2023, "FY", 80, None)]
    assert values(t, "net_income") == [(2025, "FY", 50, None), (2024, "FY", -10, None)]    # no YoY on a loss
    assert t.missing == ["net_income 2023 FY"]
    cites = {c.id: c for c in t.citations}
    assert list(cites) == [f"F{i}" for i in range(1, 6)]
    first = cites[t.rows[0].cites[0]]
    assert (first.form, first.accession, first.concept, first.doc_id) == (
        "10-K", "ACME-2025", "us-gaap:revenue", "ACME_10-K_2025")
    assert (t.stale, t.stale_note) == (False, None)


def test_n_limits_periods_but_yoy_still_sees_the_previous_year(repo):
    assert values(repo.fundamentales("ACME", ["revenue"], "anual", 1), "revenue") == [(2025, "FY", 200, 1.0)]


def test_balances_follow_the_period(repo):
    assert values(repo.fundamentales("ACME", ["total_assets"], "anual"), "total_assets") == [(2025, "FY", 900, None)]
    assert values(repo.fundamentales("ACME", ["total_assets"], "trimestral"), "total_assets") == [
        (2025, "Q4", 900, None), (2025, "Q3", 800, None)]


def test_per_share_figures_across_a_split(repo):
    t = repo.fundamentales("ACME", ["eps_diluted"], "anual", 3)
    assert values(t, "eps_diluted") == [(2025, "FY", 5.0, None), (2024, "FY", 40.0, 1.0), (2023, "FY", 20.0, None)]
    assert any("split" in n for n in t.notes)
    assert repo.fundamentales("ACME", ["eps_diluted"], "anual", 1).notes == []


def test_estimated_and_derived_quarters_are_labelled(repo):
    t = repo.fundamentales("ACME", ["eps_diluted", "revenue"], "trimestral", 1)
    assert [(r.metric, r.derived, r.estimated) for r in t.rows] == [
        ("eps_diluted", True, True), ("revenue", True, False)]
    assert any("estimación" in n for n in t.notes) and any("restando" in n for n in t.notes)
    assert t.citations[0].derived_from == "net income / average shares, FY a - 9M b"


def test_ratios_cite_both_figures(repo):
    t = repo.fundamentales("ACME", ["gross_margin", "net_margin"], "anual", 2)
    assert [(r.metric, r.fiscal_year, r.value, r.unit, r.cites) for r in t.rows] == [
        ("gross_margin", 2025, 0.6, "ratio", ["F1", "F2"]), ("net_margin", 2025, 0.25, "ratio", ["F3", "F2"]),
        ("net_margin", 2024, -0.1, "ratio", ["F4", "F5"])]
    assert t.missing == ["gross_margin 2024 FY"]


def test_stale_when_the_corpus_has_a_newer_filing(repo):
    t = repo.fundamentales("SOL", ["revenue"])
    assert t.stale and "FY2025" in t.stale_note and "20-F" in t.stale_note
    assert (t.rows[0].fiscal_year, t.rows[0].currency, t.currency) == (2024, "PEN", "PEN")


# ------------------------------------------------------------------ comparison, risks, ETF, card
def test_comparison_warns_about_calendars_currencies_staleness_and_gaps(repo):
    c = repo.comparar(["ACME", "SOL", "BND"], ["revenue"])
    assert [t.ticker for t in c.tables] == ["ACME", "SOL"]
    for text in ("calendarios fiscales distintos", "monedas distintas", "SOL: cifras FY2025", "BND: sin datos"):
        assert any(text in w for w in c.warnings), text
    assert [cite for t in c.tables for r in t.rows for cite in r.cites] == [x.id for x in c.citations] == ["F1", "F2"]


def test_risks(repo):
    risks = repo.riesgos("ACME")
    assert [(r.title, r.status, r.citation.section_id) for r in risks] == [
        ("Old risk.", "kept", "ACME_10-K_2025#s0001"), ("Reworded risk.", "new", "ACME_10-K_2025#s0002")]
    new = repo.riesgos("ACME", solo_nuevos=True)
    assert [(r.title, r.closest_title) for r in new] == [("Reworded risk.", "Previous wording.")]


def test_only_new_risks_without_a_previous_filing_is_not_an_empty_list(repo):
    assert [r.status for r in repo.riesgos("SOL")] == ["n/a"]
    with pytest.raises(NoData, match="anterior"):
        repo.riesgos("SOL", solo_nuevos=True)


def test_etf(repo):
    missing = repo.etf("BND")
    assert (missing.available, missing.facts, missing.doc_id) == (False, [], "BND_factsheet")
    assert "buscar_conocimiento" in missing.note
    fund = repo.etf("FUND")
    assert (fund.available, fund.facts[0].value_num, fund.citations[0].quote) == (True, 0.03, "Expense Ratio 0.03%")


def test_ficha(repo):
    acme = repo.ficha("ACME")
    assert acme.company.risk_level == 4 and acme.latest_docs[0].doc_id == "ACME_10-K_2025"
    assert acme.anual.rows[0].yoy == 1.0 and acme.trimestral.rows[0].fiscal_period == "Q4"
    assert (len(acme.top_risks), acme.new_risks, acme.etf) == (2, 1, None) and "reformulados" in acme.risks_note
    used = {c for t in (acme.anual, acme.trimestral) for r in t.rows for c in r.cites}
    used |= {r.citation.id for r in acme.top_risks}
    assert used == {c.id for c in acme.citations}
    sol = repo.ficha("SOL")
    assert (sol.stale, sol.trimestral, sol.new_risks, sol.risks_note) == (True, None, None, None)
    bnd = repo.ficha("BND")
    assert (bnd.anual, bnd.top_risks, bnd.etf.available, bnd.stale) == (None, [], False, False)


def test_the_database_is_read_only_and_not_locked_between_calls(repo, db_path):
    with repo._db() as con, pytest.raises(repo_module.sqlite3.OperationalError, match="readonly"):
        con.execute("DELETE FROM companies")
    repo.company("ACME")
    db_path.replace(db_path.with_name("moved.db"))      # on Windows this fails if a handle stays open


def test_module_functions_use_the_default_database():
    assert repo_module._default._path == kb.KNOWLEDGE_DB
    assert repo_module.ficha.__self__ is repo_module._default
