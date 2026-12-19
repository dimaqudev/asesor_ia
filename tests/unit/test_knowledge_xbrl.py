"""knowledge/xbrl.py: fiscal calendar, duration, duplicates, derived quarters and the cases where deriving a
quarter by subtraction would be wrong (EPS, stock splits, restatements), currency, and the cached download."""
from __future__ import annotations

import json
from datetime import date

import pytest

from common.hashing import sha256_bytes
from knowledge import xbrl
from knowledge.xbrl import duration_of, fiscal_quarter_of, load_metrics, normalise

Q1, M6, M9, FY = (("2025-01-01", end) for end in ("2025-03-31", "2025-06-30", "2025-09-30", "2025-12-31"))
Q3, Q4 = ("2025-07-01", "2025-09-30"), ("2025-10-01", "2025-12-31")
SHARES = "WeightedAverageNumberOfDilutedSharesOutstanding"
BASIC = "WeightedAverageNumberOfSharesOutstandingBasic"


def fact(period: tuple[str | None, str], val: float, filed: str = "2026-02-01", accn: str | None = None,
         form: str = "10-K") -> dict:
    start, end = period
    return ({"start": start} if start else {}) | {"end": end, "val": val, "filed": filed, "form": form,
                                                  "accn": accn or f"acc-{filed}"}


def run(concepts: dict[str, list[dict]]) -> dict[tuple, xbrl.FactRow]:
    def unit(name: str) -> str:
        if name.startswith("Weighted"):
            return "shares"
        return "USD/shares" if "PerShare" in name else "USD"

    facts = {"us-gaap": {name: {"units": {unit(name): rows}} for name, rows in concepts.items()}}
    rows = normalise({"facts": facts}, "ACME", "USD", "12-31", load_metrics())
    assert len({(r.metric, r.period_end, r.duration, r.fiscal_period) for r in rows}) == len(rows)
    return {(r.metric, r.fiscal_year, r.fiscal_period): r for r in rows}


# ------------------------------------------------------------------ calendar and duration
@pytest.mark.parametrize("end,fye,expected", [
    ("2026-09-26", "09-26", (2026, 4)), ("2025-09-27", "09-26", (2025, 4)), ("2022-09-24", "09-26", (2022, 4)),
    ("2025-12-27", "09-26", (2026, 1)), ("2026-03-28", "09-26", (2026, 2)), ("2026-06-27", "09-26", (2026, 3)),
    ("2026-09-30", "06-30", (2027, 1)), ("2026-03-31", "06-30", (2026, 3)),
    ("2026-01-25", "01-25", (2026, 4)), ("2021-01-31", "01-25", (2021, 4)), ("2026-10-25", "01-25", (2027, 3)),
    ("2024-12-31", "12-31", (2024, 4)), ("2026-02-15", "12-31", (2026, None)),
])
def test_fiscal_quarter(end, fye, expected):
    assert fiscal_quarter_of(date.fromisoformat(end), fye) == expected


@pytest.mark.parametrize("start,end,expected", [
    (None, "2025-12-31", "instant"), ("2025-01-01", "2025-03-31", "Q"), ("2022-09-25", "2022-12-31", "Q"),
    ("2025-01-01", "2025-06-30", "YTD"), ("2025-01-01", "2025-12-31", "FY"), ("2022-09-25", "2023-09-30", "FY")])
def test_duration(start, end, expected):
    assert duration_of(start, end) == expected


# ------------------------------------------------------------------ selection
def test_latest_filed_wins_and_the_citation_follows_it():
    r = run({"NetIncomeLoss": [fact(FY, 100, "2026-02-01"), fact(FY, 90, "2027-02-01")]})
    assert (r["net_income", 2025, "FY"].value, r["net_income", 2025, "FY"].accession) == (90, "acc-2027-02-01")


def test_first_concept_with_data_in_the_period_wins():
    old = ("2024-01-01", "2024-12-31")
    r = run({"RevenueFromContractWithCustomerExcludingAssessedTax": [fact(FY, 200)],
             "Revenues": [fact(FY, 999), fact(old, 150)]})
    assert r["revenue", 2025, "FY"].value == 200
    assert (r["revenue", 2024, "FY"].value, r["revenue", 2024, "FY"].concept) == (150, "us-gaap:Revenues")


def test_a_reported_quarter_beats_a_derived_one_of_a_preferred_concept():
    r = run({"RevenueFromContractWithCustomerExcludingAssessedTax": [fact(FY, 200), fact(M9, 140)],
             "Revenues": [fact(Q4, 61)]})
    assert (r["revenue", 2025, "Q4"].value, r["revenue", 2025, "Q4"].derived) == (61, 0)


def test_only_periods_of_the_fiscal_calendar_and_periodic_forms():
    r = run({"NetIncomeLoss": [fact(("2024-07-01", "2025-06-30"), 1), fact(("2025-02-15", "2025-05-15"), 2),
                               fact(("2025-01-01", "2025-11-15"), 3), fact(FY, 4, form="8-K")],
             "Assets": [fact((None, "2025-02-15"), 5), fact((None, "2025-12-31"), 6)]})
    assert {k: v.value for k, v in r.items()} == {("total_assets", 2025, "Q4"): 6}


def test_only_the_reporting_currency():
    units = {"USD": [fact(FY, 7, form="20-F")], "PEN": [fact(FY, 27, form="20-F")]}
    facts = {"ifrs-full": {"Revenue": {"units": units}}}
    rows = normalise({"facts": facts}, "BAP", "PEN", "12-31", load_metrics())
    assert [(r.value, r.unit, r.currency) for r in rows] == [(27, "PEN", "PEN")]


# ------------------------------------------------------------------ derived quarters
def test_missing_quarters_come_from_the_year_to_date_chain():
    r = run({"NetCashProvidedByUsedInOperatingActivities": [fact(Q1, 10), fact(M6, 25), fact(M9, 45), fact(FY, 70)]})
    got = {p: (r["operating_cash_flow", 2025, p].value, r["operating_cash_flow", 2025, p].derived)
           for p in ("Q1", "Q2", "Q3", "Q4")}
    assert got == {"Q1": (10, 0), "Q2": (15, 1), "Q3": (20, 1), "Q4": (25, 1)}
    q4 = r["operating_cash_flow", 2025, "Q4"]
    assert (q4.period_start, q4.period_end, q4.duration, q4.estimated) == (*Q4, "Q", 0)
    assert q4.derived_from == "FY acc-2026-02-01 - 9M acc-2026-02-01"


def test_an_amount_restated_on_one_side_only_is_not_subtracted():
    nine_months = fact(M9, 140, "2025-11-01")
    r = run({"NetIncomeLoss": [nine_months, fact(FY, 200, "2026-02-01"), fact(FY, 230, "2027-02-01")]})
    assert ("net_income", 2025, "Q4") not in r
    r = run({"NetIncomeLoss": [nine_months, fact(M9, 160, "2026-11-01"), fact(FY, 200, "2026-02-01"),
                               fact(FY, 230, "2027-02-01")]})
    assert r["net_income", 2025, "Q4"].value == 70


def test_a_negative_derived_dividend_is_left_empty():
    r = run({"CommonStockDividendsPerShareDeclared": [fact(M9, 0.28), fact(FY, 0.115)],
             BASIC: [fact(M9, 100), fact(FY, 100)]})
    assert ("dividends_per_share", 2025, "Q4") not in r


def eps_case(fy_shares: float, m9_shares: float, fy_eps: float) -> dict[tuple, xbrl.FactRow]:
    """9M: income 90; FY: income 190. The company bought back or split shares during Q4."""
    return run({"NetIncomeLoss": [fact(M9, 90), fact(FY, 190)], SHARES: [fact(M9, m9_shares), fact(FY, fy_shares)],
                "EarningsPerShareDiluted": [fact(M9, 90 / m9_shares), fact(FY, fy_eps)]})


def test_q4_eps_is_estimated_from_income_and_shares_never_subtracted():
    eps = eps_case(fy_shares=95, m9_shares=100, fy_eps=2.0)["eps_diluted", 2025, "Q4"]
    implied = (95 * 365 - 100 * 273) / 92                       # about 80 shares on average in Q4
    assert eps.value == round((190 - 90) / implied, 2) == 1.25
    assert eps.value != round(2.0 - 0.9, 2)                     # FY EPS - 9M EPS would say 1.10
    assert (eps.derived, eps.estimated) == (1, 1)
    assert eps.derived_from.startswith("net income / average shares, FY ")


def test_q4_eps_is_empty_without_shares_or_income_or_across_a_split():
    assert ("eps_diluted", 2025, "Q4") not in eps_case(fy_shares=1000, m9_shares=100, fy_eps=0.19)   # 10:1 split
    eps = {"EarningsPerShareDiluted": [fact(M9, 0.9), fact(FY, 2.0)]}
    assert ("eps_diluted", 2025, "Q4") not in run(eps | {"NetIncomeLoss": [fact(M9, 90), fact(FY, 190)]})
    assert ("eps_diluted", 2025, "Q4") not in run(eps | {SHARES: [fact(M9, 100), fact(FY, 95)]})


def test_a_reported_q4_eps_is_kept_as_is():
    r = run({"NetIncomeLoss": [fact(M9, 90), fact(FY, 190)], SHARES: [fact(M9, 100), fact(FY, 95)],
             "EarningsPerShareDiluted": [fact(M9, 0.9), fact(FY, 2.0), fact(Q4, 1.21)]})
    assert (r["eps_diluted", 2025, "Q4"].value, r["eps_diluted", 2025, "Q4"].estimated) == (1.21, 0)


def test_dividends_are_subtracted_only_on_one_split_basis():
    def q4(fy_shares: float, fy_dividend: float):
        return run({"CommonStockDividendsPerShareDeclared": [fact(M9, 0.75), fact(FY, fy_dividend)],
                    BASIC: [fact(M9, 100), fact(FY, fy_shares)]}).get(("dividends_per_share", 2025, "Q4"))
    assert (q4(99, 1.0).value, q4(99, 1.0).estimated) == (0.25, 0)
    assert q4(50, 2.0) is None                      # reverse split: 2.0 - 0.75 mixes two kinds of share


def test_basis_shares_fall_back_to_another_period_of_the_same_filing_only():
    r = run({"CommonStockDividendsPerShareDeclared": [fact(Q3, 0.25, accn="A"), fact(Q4, 0.25, accn="B")],
             BASIC: [fact(FY, 99, accn="A")]})
    assert r["dividends_per_share", 2025, "Q3"].basis_shares == 99
    assert r["dividends_per_share", 2025, "Q4"].basis_shares is None


# ------------------------------------------------------------------ download (no network)
def test_download_caches_by_sha256(tmp_path, capsys):
    calls, pauses = [], []

    def get(url: str) -> bytes:
        calls.append(url)
        return b'{"facts": {}}'

    tickers = {"AAPL": 320193, "BAP": 1001290}
    manifest = xbrl.download(tickers, tmp_path, get=get, sleep=pauses.append)
    assert calls == ["https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json",
                     "https://data.sec.gov/api/xbrl/companyfacts/CIK0001001290.json"]
    assert pauses == [0.2]
    assert manifest["AAPL"]["sha256"] == sha256_bytes(b'{"facts": {}}')
    assert xbrl.load_xbrl_manifest(tmp_path) == manifest
    xbrl.download(tickers, tmp_path, get=get, sleep=pauses.append)
    assert len(calls) == 2                                             # cached
    (tmp_path / "CIK0000320193.json").write_bytes(b"corrupted")
    xbrl.download(tickers, tmp_path, get=get, sleep=pauses.append)
    assert len(calls) == 3                                             # only the damaged file


def test_download_rejects_an_html_error_page(tmp_path):
    with pytest.raises(json.JSONDecodeError):
        xbrl.download({"AAPL": 320193}, tmp_path, get=lambda url: b"<html>blocked</html>", sleep=lambda s: None)
    assert not list(tmp_path.glob("CIK*.json"))


def test_stock_ciks_come_from_the_corpus():
    assert xbrl.stock_ciks() == {"AAPL": 320193, "MSFT": 789019, "NVDA": 1045810, "BAP": 1001290}
