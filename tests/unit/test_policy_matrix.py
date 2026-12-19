"""The 6 simulated clients against the 9 assets, one share each. Expected results were written by hand from the
policies, before running the engine; the arithmetic is next to each client. Prices: tests/policy_cases.PRICES."""
from __future__ import annotations

import random

import pytest

from advisor.policy import PolicyInput, evaluate, load_rules
from tests.policy_cases import ASSETS, PRICES, bought, failures, holding, judge, purchase

OK, REVIEW, EXPIRED = "suitable", "needs_human_review", "cannot_evaluate"
ETFS = ("AGG", "IEF", "TLT", "LQD", "IVV")
BAD_STOCK = {"risk_level", "issuer_concentration"}

# A set means `not_suitable` because of exactly those rules.
EXPECTED: dict[str, dict[str, str | set[str]]] = {
    # Conservative, total 53,287.50. Stocks: level 4-5 against a maximum of 3, and a 0% limit per issuer.
    # AGG is already 25,000 = 46.9%, over the 30% per ETF. IVV: 6,600 = 12.4%, under 20% of equity.
    "C001": {"AAPL": BAD_STOCK, "MSFT": BAD_STOCK, "NVDA": BAD_STOCK, "BAP": BAD_STOCK,
             "AGG": {"issuer_concentration"}, "IEF": OK, "TLT": OK, "LQD": OK, "IVV": OK},
    # Moderate, total 60,001.25. NVDA is level 5. AGG: 22,100 = 36.8% of 40%. IVV: 18,600 = 31%.
    "C002": {"AAPL": OK, "MSFT": OK, "NVDA": {"risk_level"}, "BAP": OK, **dict.fromkeys(ETFS, OK)},
    # Aggressive, total 150,000. AAPL: 23,230 = 15.5% of 20%. IVV: 72,600 = 48.4% of 60%.
    "C003": {"AAPL": OK, "MSFT": OK, "NVDA": OK, "BAP": OK, **dict.fromkeys(ETFS, OK)},
    # Aggressive, 75 years old: any level 4-5 needs a human.
    "C004": {"AAPL": REVIEW, "MSFT": REVIEW, "NVDA": REVIEW, "BAP": REVIEW, **dict.fromkeys(ETFS, OK)},
    # Questionnaire of 2025-10-15: expired.
    "C005": dict.fromkeys(ASSETS, EXPIRED),
    # Moderate, six-month horizon, no emergency fund, total 15,000. IVV: 6,600 = 44%, over 40%.
    "C006": {"AAPL": {"horizon"}, "MSFT": {"horizon"}, "NVDA": {"risk_level", "horizon", "emergency_fund"},
             "BAP": {"horizon"}, "AGG": OK, "IEF": OK, "TLT": OK, "LQD": OK, "IVV": {"issuer_concentration"}},
}


def test_the_table_covers_every_pair():
    assert sum(len(v) for v in EXPECTED.values()) == 54 and all(v.keys() == ASSETS.keys() for v in EXPECTED.values())


@pytest.mark.parametrize(("client", "ticker"), [(c, t) for c, row in EXPECTED.items() for t in row])
def test_verdict(client, ticker):
    expected = EXPECTED[client][ticker]
    r = judge(client, ticker)
    if isinstance(expected, set):
        assert (r.verdict, failures(r)) == ("not_suitable", expected)
    else:
        assert r.verdict == expected


CONDITIONS = {"profile_current", "risk_level", "horizon", "emergency_fund", "daily_orders"}


def _random_purchase(rng: random.Random) -> PolicyInput:
    tickers = rng.sample(list(PRICES), rng.randint(0, 6))
    prices = {t: round(p * rng.uniform(0.5, 1.8), 2) for t, p in PRICES.items()}
    orders = [bought(rng.choice(list(PRICES)), round(rng.uniform(100, 9_000), 2)) for _ in range(rng.randint(0, 3))]
    ticker = rng.choice(list(PRICES))
    return purchase(
        "C002", ticker, 1, profile_profile=rng.choice(["conservador", "moderado", "agresivo"]),
        holdings=[holding(t, rng.randint(1, 150), prices[t]) for t in tickers], price_usd=prices[ticker],
        cash_usd=round(rng.uniform(0, 60_000), 2), buying_power_usd=round(rng.uniform(0, 60_000), 2),
        bought_today=orders, committed=orders[:rng.randint(0, len(orders))])


def test_max_qty_is_the_largest_purchase_that_passes():
    rules, rng, interesting, bindings = load_rules(), random.Random(7), 0, set()
    for _ in range(1_500):
        x = _random_purchase(rng)
        r = evaluate(x, rules)
        if failures(r) & CONDITIONS:
            assert (r.max_qty, r.max_amount_usd) == (0, 0)
            continue
        bindings.add(r.binding_rule)
        over = evaluate(x.model_copy(update={"qty": r.max_qty + 1}), rules)
        assert over.verdict == "not_suitable" and r.binding_rule in failures(over)
        if r.max_qty:
            interesting += 1
            at = evaluate(x.model_copy(update={"qty": r.max_qty}), rules)
            assert at.verdict == "suitable" and at.max_qty == r.max_qty
    assert interesting > 400
    assert bindings == {"issuer_concentration", "sector_concentration", "stock_aggregate", "equity_aggregate",
                        "order_limit", "order_splitting", "buying_power"}       # every cap was the limiting one
