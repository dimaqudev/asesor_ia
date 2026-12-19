"""Each rule at its exact limit and one cent, share or day to each side, plus missing data and verdict priority."""
from __future__ import annotations

from datetime import date

import pytest
from pydantic import ValidationError

from advisor.policy.engine import ORDER
from tests.policy_cases import bought, failures, holding, judge, purchase, status

CASH_ONLY = {"holdings": [], "cash_usd": 100_000.0}        # total 100,000: 1% = 1,000


def test_demo_c002_buys_5_msft():
    r = judge("C002", "MSFT", 5)
    assert r.verdict == "suitable" and not failures(r)
    assert r.pct_portfolio_after == pytest.approx(2_500 / 60_001.25 * 100, abs=1e-3)
    assert (r.max_amount_usd, r.max_qty, r.binding_rule) == (6_000.12, 12, "issuer_concentration")   # 10% of total
    assert [c.rule_id for c in r.checks] == list(ORDER) and not r.estimated


def test_c001_nvda_explains_every_reason():
    r = judge("C001", "NVDA", 10)
    assert failures(r) == {"risk_level", "issuer_concentration"}
    assert (r.max_qty, r.max_amount_usd, r.binding_rule) == (0, 0, "risk_level")
    assert all(c.source.quote and c.detail for c in r.checks)


def test_c003_order_over_25_000_fails_only_the_order_limit():
    assert judge("C003", "NVDA", 1, price_usd=25_000.0).verdict == "suitable"
    assert failures(judge("C003", "NVDA", 1, price_usd=25_000.01)) == {"order_limit"}


def test_c003_two_orders_the_same_day_are_one_split_order():
    r = judge("C003", "NVDA", 1, price_usd=10_000.01, bought_today=[bought("NVDA", 15_000)])
    assert failures(r) == {"order_splitting"}
    assert judge("C003", "NVDA", 1, price_usd=10_000.0, bought_today=[bought("NVDA", 15_000)]).verdict == "suitable"
    assert judge("C003", "NVDA", 1, price_usd=15_000.0, bought_today=[bought("MSFT", 15_000)]).verdict == "suitable"


# ------------------------------------------------------------------ conditions
@pytest.mark.parametrize(("done", "today", "ok"), [
    ("2025-12-19", date(2026, 12, 18), True), ("2025-12-18", date(2026, 12, 18), False),
    ("2026-12-18", date(2026, 12, 18), True), ("2026-12-19", date(2026, 12, 18), False),      # dated in the future
    ("2024-02-29", date(2025, 2, 27), True), ("2024-02-29", date(2025, 2, 28), False),
])
def test_profile_expires_after_twelve_months(done, today, ok):
    r = judge("C002", "MSFT", profile_questionnaire_date=done, today=today)
    assert (r.verdict == "suitable") is ok and (status(r, "profile_current") == "pass") is ok
    assert ok or (r.verdict == "cannot_evaluate" and r.max_qty == 0)


def test_no_profile_cannot_be_evaluated():
    r = judge("C002", "MSFT", profile=None)
    assert r.verdict == "cannot_evaluate" and r.profile_version is None
    assert {c.rule_id for c in r.checks if c.status == "not_evaluated"} >= {"risk_level", "issuer_concentration"}


def test_an_expired_profile_still_reports_the_other_failures():
    r = judge("C005", "NVDA")
    assert r.verdict == "cannot_evaluate" and failures(r) == {"profile_current", "risk_level"}


@pytest.mark.parametrize(("beta", "level"), [(None, 4), (1.5, 4), (1.51, 5), (0.2, 4)])
def test_a_high_beta_raises_a_stock_to_level_5(beta, level):
    r = judge("C002", "AAPL", beta=beta)
    assert r.risk_level == level and (failures(r) == {"risk_level"}) is (level == 5)
    assert ("Sin beta" in next(c.detail for c in r.checks if c.rule_id == "risk_level")) is (beta is None)


def test_beta_never_lowers_a_level_nor_touches_etfs():
    assert judge("C003", "NVDA", beta=0.5).risk_level == 5
    assert "beta 1.70" in judge("C003", "NVDA", beta=1.7).risk_basis            # the live beta is the better reason
    assert judge("C003", "IVV", beta=3.0).risk_level == 3


@pytest.mark.parametrize(("years", "ok"), [(0.99, False), (1.0, True)])
def test_horizon(years, ok):
    r = judge("C002", "MSFT", client_horizon_years=years)
    assert (failures(r) == {"horizon"}) is not ok
    assert judge("C002", "IVV", client_horizon_years=years).verdict == "suitable"          # level 3


def test_emergency_fund_is_only_for_level_5():
    assert failures(judge("C003", "NVDA", client_emergency_fund=False)) == {"emergency_fund"}
    assert judge("C003", "MSFT", client_emergency_fund=False).verdict == "suitable"


@pytest.mark.parametrize(("orders", "ok"), [(4, True), (5, False)])
def test_five_buys_a_day(orders, ok):
    r = judge("C003", "MSFT", bought_today=[bought("IVV", 600)] * orders)
    assert (failures(r) == {"daily_orders"}) is not ok


@pytest.mark.parametrize(("over", "verdict"), [
    ({"client_age": 70}, "suitable"), ({"client_age": 71}, "needs_human_review"),
    ({"client_experience": "ninguna"}, "needs_human_review"),
    ({"client_income_source": "pension"}, "needs_human_review"),
])
def test_vulnerable_clients_need_a_human_for_levels_4_and_5(over, verdict):
    assert judge("C002", "MSFT", **over).verdict == verdict
    assert judge("C002", "IVV", **over).verdict == "suitable"


# ------------------------------------------------------------------ caps, at the cent
@pytest.mark.parametrize(("profile", "ticker", "held", "limit_usd", "rule"), [
    ("moderado", "MSFT", [], 10_000, "issuer_concentration"),
    ("agresivo", "MSFT", [("AAPL", 25_000)], 15_000, "sector_concentration"),              # 40% of technology
    ("moderado", "MSFT", [("AAPL", 9_000), ("NVDA", 9_000)], 7_000, "sector_concentration"),   # 25%
    ("moderado", "BAP", [("AAPL", 10_000), ("MSFT", 10_000), ("NVDA", 8_000)], 7_000, "stock_aggregate"),
    ("conservador", "IVV", [], 20_000, "equity_aggregate"),
    ("moderado", "IVV", [("IVV", 35_000)], 5_000, "issuer_concentration"),
    ("agresivo", "IVV", [("IVV", 50_000)], 10_000, "issuer_concentration"),
    ("conservador", "LQD", [("LQD", 15_000)], 15_000, "issuer_concentration"),
    ("moderado", "TLT", [], 20_000, "order_limit"),                                        # 20% < 25,000
])
def test_caps_at_the_exact_limit(profile, ticker, held, limit_usd, rule):
    over = {"profile_profile": profile, "holdings": [holding(t, 1, usd) for t, usd in held],
            "cash_usd": 100_000.0 - sum(usd for _, usd in held)}
    at = judge("C002", ticker, 1, price_usd=float(limit_usd), **over)
    assert at.verdict == "suitable" and (at.max_amount_usd, at.max_qty) == (limit_usd, 1)
    assert at.binding_rule == rule
    assert rule in failures(judge("C002", ticker, 1, price_usd=limit_usd + 0.01, **over))


@pytest.mark.parametrize(("amount", "expected"), [(9_000.0, "pass"), (9_000.01, "warn"), (10_000.01, "fail")])
def test_warns_above_90_percent_of_the_limit_without_blocking(amount, expected):
    r = judge("C002", "MSFT", 1, price_usd=amount, **CASH_ONLY)
    assert status(r, "issuer_concentration") == expected
    assert (r.verdict == "suitable") is (expected != "fail")


def test_treasury_etfs_have_no_issuer_limit():
    r = judge("C001", "TLT", 1, holdings=[holding("TLT", 1, 90_000.0)], cash_usd=10_000.0)
    assert r.verdict == "suitable" and r.binding_rule == "buying_power"


def test_a_position_over_its_limit_blocks_new_purchases():
    r = judge("C002", "MSFT", None, holdings=[holding("MSFT", 1, 11_000.0)], cash_usd=89_000.0)
    assert failures(r) == {"issuer_concentration"} and r.max_qty == 0


def test_an_analysis_at_exactly_the_limit_has_no_room_left():
    r = judge("C006", "IVV", None)                                              # 6,000 of 15,000 = 40%, the limit
    assert failures(r) == {"issuer_concentration"} and r.max_amount_usd == 0


def test_etfs_do_not_count_towards_the_sector_of_the_stocks():
    etf = holding("LQD", 1, 30_000.0)
    tech_etf = etf.model_copy(update={"asset": etf.asset.model_copy(update={"sector": "Tecnología"})})
    r = judge("C002", "MSFT", 1, holdings=[tech_etf], cash_usd=70_000.0)
    assert r.verdict == "suitable" and status(r, "sector_concentration") == "pass"


def test_orders_in_progress_use_up_room_and_cash():
    pending = [bought("MSFT", 6_000)]
    r = judge("C002", "MSFT", 1, price_usd=4_000.01, committed=pending, **CASH_ONLY)
    assert failures(r) == {"issuer_concentration"} and r.pct_portfolio_after == pytest.approx(10.0)
    assert judge("C002", "MSFT", 1, price_usd=4_000.0, committed=pending, **CASH_ONLY).verdict == "suitable"
    r = judge("C002", "TLT", 1, price_usd=4_000.01, committed=pending)         # 10,000 of cash, 6,000 spoken for
    assert failures(r) == {"buying_power"}


@pytest.mark.parametrize(("power", "ok"), [(500.0, True), (499.99, False), (-5.0, False)])
def test_alpaca_buying_power_also_limits(power, ok):
    r = judge("C002", "MSFT", 1, buying_power_usd=power)
    assert (failures(r) == {"buying_power"}) is not ok and (ok or r.max_qty == 0)


def test_growth_profiles_get_a_reference_range_not_a_limit():
    r = judge("C002", "IVV", 1, holdings=[], cash_usd=1_000_000.0)
    check = next(c for c in r.checks if c.rule_id == "equity_aggregate")
    assert check.status == "pass" and (check.numbers["reference_low"], check.numbers["reference_high"]) == (40, 60)


# ------------------------------------------------------------------ missing data
@pytest.mark.parametrize("over", [
    {"price_usd": None}, {"buying_power_usd": None}, {"holdings": [holding("IVV", 30, source="avg_cost")]},
])
def test_an_order_with_missing_data_cannot_be_evaluated(over):
    r = judge("C002", "MSFT", 5, **over)
    assert r.verdict == "cannot_evaluate" and not failures(r)
    assert r.max_amount_usd is r.max_qty is r.binding_rule is None
    assert any("Falta" in c.detail or "No se pudo" in c.detail for c in r.checks)


@pytest.mark.parametrize("over", [
    {"price_usd": None}, {"buying_power_usd": None}, {"holdings": [holding("IVV", 30, source="avg_cost")]},
])
def test_an_analysis_with_missing_data_is_an_estimate(over):
    r = judge("C002", "MSFT", None, **over)
    assert r.verdict == "suitable" and r.estimated and r.max_amount_usd > 0
    assert (r.max_qty is None) is ("price_usd" in over)
    assert not judge("C002", "MSFT", None).estimated


def test_a_failure_wins_over_missing_data_and_over_review():
    assert judge("C001", "NVDA", 1, price_usd=None).verdict == "not_suitable"
    r = judge("C004", "NVDA", 1, price_usd=25_000.0)
    assert r.verdict == "not_suitable" and status(r, "vulnerable_review") == "review"
    assert judge("C004", "NVDA", 1, buying_power_usd=None).verdict == "cannot_evaluate"


def test_an_empty_portfolio_has_no_room():
    r = judge("C002", "MSFT", 1, holdings=[], cash_usd=0.0)
    assert r.verdict == "not_suitable" and r.max_qty == 0 and r.pct_portfolio_after is None


@pytest.mark.parametrize("over", [
    {"qty": None, "purpose": "order"}, {"qty": 0}, {"qty": -1}, {"qty": 1.5}, {"price_usd": 0.0},
    {"price_usd": float("nan")}, {"cash_usd": float("inf")},
])
def test_impossible_inputs_are_rejected(over):
    with pytest.raises(ValidationError):
        purchase("C002", "MSFT", **over)
