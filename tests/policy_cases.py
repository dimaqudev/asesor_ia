"""Builders for policy-engine tests: the real asset catalog and simulated clients, with fixed prices and date."""
from __future__ import annotations

from datetime import date

import yaml

from advisor.policy import Commitment, Holding, PolicyInput, SuitabilityResult, evaluate, load_rules
from common.paths import DATA, ROOT
from knowledge.ops import Client, Profile
from knowledge.repo import Company

TODAY = date(2026, 12, 18)
PRICES = {"AAPL": 230.0, "MSFT": 500.0, "NVDA": 180.0, "BAP": 280.0, "AGG": 100.0, "IEF": 95.25, "TLT": 88.0,
          "LQD": 110.0, "IVV": 600.0}
CLIENTS = {c["client_id"]: c for c in
           yaml.safe_load((DATA / "clients" / "clients.yaml").read_text(encoding="utf-8"))["clients"]}


def _asset(ticker: str, a: dict) -> Company:
    return Company(ticker=ticker, name=a.get("name", ticker), asset_type=a["asset_type"],
                   asset_class=a["asset_class"], cik=None, exchange=None, sector=a["sector"],
                   industry=a["industry"], currency=a["currency"],
                   listing_currency=a["listing_currency"], fiscal_year_end=None, fiscal_year_end_rule=None,
                   risk_level=a["risk_level"], risk_basis=a["risk_basis"], treasury_etf=a.get("treasury_etf", False),
                   broad_market=a.get("broad_market", False))


ASSETS = {t: _asset(t, a) for t, a in
          yaml.safe_load((ROOT / "config" / "assets.yaml").read_text(encoding="utf-8"))["assets"].items()}


def holding(ticker: str, qty: float, price: float | None = None, source: str = "market") -> Holding:
    return Holding(asset=ASSETS[ticker], qty=qty, price=PRICES[ticker] if price is None else price,
                   price_source=source)


def bought(ticker: str, amount: float) -> Commitment:
    return Commitment(asset=ASSETS[ticker], amount_usd=amount)


def purchase(client_id: str, ticker: str, qty: int | None = 1, **over) -> PolicyInput:
    """An order for a simulated client. `over` replaces PolicyInput fields; client_*/profile_* edit the client."""
    c = CLIENTS[client_id]
    client = {k: c[k] for k in ("client_id", "alias", "age", "experience", "income_source", "emergency_fund",
                                "horizon_years")}
    profile = {"client_id": client_id, **c["profile"]}
    for k in [k for k in over if k.startswith(("client_", "profile_"))]:
        target, field = k.split("_", 1)
        (client if target == "client" else profile)[field] = over.pop(k)
    fields = dict(client=Client(**client), profile=Profile(**profile), asset=ASSETS[ticker],
                  holdings=[holding(p["ticker"], p["qty"]) for p in c["positions"]], cash_usd=c["cash_usd"],
                  buying_power_usd=100_000.0, price_usd=PRICES[ticker], qty=qty, today=TODAY,
                  purpose="order" if qty else "analysis")
    return PolicyInput(**{**fields, **over})


def judge(*args, **kw) -> SuitabilityResult:
    return evaluate(purchase(*args, **kw), load_rules())


def failures(r: SuitabilityResult) -> set[str]:
    return {c.rule_id for c in r.failed()}


def status(r: SuitabilityResult, rule_id: str) -> str:
    return next(c.status for c in r.checks if c.rule_id == rule_id)
