"""Is this purchase suitable for this client, and up to what amount? Decided here, in code; the LLM only explains it.

Pure: prices, account, orders of the day and even the date arrive in PolicyInput. Every rule is always evaluated, even
after one fails, so the answer can give all the reasons. Two kinds of rule:
  - conditions (profile, risk level, horizon...): they hold or not, whatever the amount;
  - caps: how many more dollars of the asset fit. The smallest cap is the maximum purchase.
Percentages are of the total portfolio (positions at current price + cash), which buying with cash does not change.
Purchases sent but not filled count as exposure and as spent cash: two orders that fit alone may not fit together.
Missing data never turns into a pass: for an order it is `not_evaluated`, which ends in `cannot_evaluate`.
"""
from __future__ import annotations

import calendar
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_DOWN, Decimal
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, model_validator

from advisor.policy.rules import PolicyRules, Source
from knowledge.ops import Client, Profile
from knowledge.repo import Company

Verdict = Literal["suitable", "not_suitable", "needs_human_review", "cannot_evaluate"]
Status = Literal["pass", "warn", "fail", "review", "not_evaluated"]
Positive = Annotated[FiniteFloat, Field(gt=0)]
NonNegative = Annotated[FiniteFloat, Field(ge=0)]
CENT = Decimal("0.01")
ZERO = Decimal(0)


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Holding(_Model):
    asset: Company
    qty: NonNegative
    price: Positive | None
    price_source: Literal["market", "avg_cost"]


class Commitment(_Model):
    """A purchase already sent: `committed` ones are not filled yet, `bought_today` ones may be."""
    asset: Company
    amount_usd: NonNegative


class PolicyInput(_Model):
    client: Client
    profile: Profile | None
    asset: Company
    holdings: list[Holding]
    cash_usd: FiniteFloat
    committed: list[Commitment] = []
    bought_today: list[Commitment] = []
    buying_power_usd: FiniteFloat | None
    price_usd: Positive | None
    beta: FiniteFloat | None = None
    qty: Annotated[int, Field(gt=0)] | None = None      # None: analysis without an amount
    purpose: Literal["analysis", "order"]
    today: date

    @model_validator(mode="after")
    def _order_has_quantity(self) -> PolicyInput:
        if self.purpose == "order" and self.qty is None:
            raise ValueError("an order needs a quantity")
        return self


class Check(_Model):
    rule_id: str
    status: Status
    detail: str                          # Spanish, shown to the user
    numbers: dict[str, float | None] = {}
    source: Source


class SuitabilityResult(_Model):
    verdict: Verdict
    ticker: str
    risk_level: int
    risk_basis: str
    checks: list[Check]
    max_amount_usd: float | None
    max_qty: int | None                  # whole shares
    binding_rule: str | None             # the rule that sets the maximum
    pct_portfolio_after: float | None
    profile_version: int | None
    rules_version: str
    estimated: bool                      # valued with purchase costs or without market data: never for an order

    def failed(self) -> list[Check]:
        return [c for c in self.checks if c.status == "fail"]


def _d(x: float | int) -> Decimal:
    return Decimal(str(x))


def _usd(x: Decimal) -> str:
    return f"USD {x.quantize(CENT, ROUND_DOWN):,}"


def _pct(part: Decimal, total: Decimal) -> Decimal:
    return part / total * 100 if total > 0 else ZERO


def _add_months(d: date, months: int) -> date:
    year, month0 = divmod(d.year * 12 + d.month - 1 + months, 12)
    return date(year, month0 + 1, min(d.day, calendar.monthrange(year, month0 + 1)[1]))


def profile_expiry(profile: Profile, rules: PolicyRules) -> date:
    """First day on which the questionnaire no longer allows purchases."""
    return _add_months(date.fromisoformat(profile.questionnaire_date), rules.profile_max_age_months.value)


def profile_in_force(profile: Profile, rules: PolicyRules, today: date) -> bool:
    return date.fromisoformat(profile.questionnaire_date) <= today < profile_expiry(profile, rules)


def _is_stock(a: Company) -> bool:
    return a.asset_type == "stock"


def _is_equity(a: Company) -> bool:
    return a.asset_class == "renta_variable"


@dataclass
class _Cap:
    """Room left under an amount limit. `room` None: there is no such limit for this purchase."""
    check: Check
    room: Decimal | None


class _Evaluation:
    def __init__(self, x: PolicyInput, rules: PolicyRules):
        self.x, self.r = x, rules
        self.order = x.purpose == "order"
        self.profile = x.profile.profile if x.profile else None
        self.price = _d(x.price_usd) if x.price_usd is not None else None
        self.amount = self.price * x.qty if self.price is not None and x.qty is not None else None
        self.level, self.basis = self._risk_level()
        self.total, self.unpriced = self._total()
        self.estimated = not self.order and (
            self.price is None or x.buying_power_usd is None or any(h.price_source != "market" for h in x.holdings))

    def _risk_level(self) -> tuple[int, str]:
        a, beta = self.x.asset, self.x.beta
        limit, level = self.r.high_volatility_beta.value, self.r.high_volatility_level.value
        if _is_stock(a) and beta is not None and _d(beta) > limit:
            return level, f"{self.r.high_volatility_beta.source.label}: beta {beta:.2f}, mayor a {limit}"
        return a.risk_level, a.risk_basis

    def _total(self) -> tuple[Decimal | None, list[str]]:
        """Portfolio value, or None plus the positions that could not be valued. An order needs market prices."""
        missing = [h.asset.ticker for h in self.x.holdings
                   if h.price is None or (self.order and h.price_source != "market")]
        if missing:
            return None, missing
        return _d(self.x.cash_usd) + sum((_d(h.qty) * _d(h.price) for h in self.x.holdings), ZERO), []

    def _exposure(self, applies: Callable[[Company], bool]) -> Decimal:
        held = sum((_d(h.qty) * _d(h.price) for h in self.x.holdings if applies(h.asset)), ZERO)
        return held + self._sum(c for c in self.x.committed if applies(c.asset))

    @staticmethod
    def _sum(items: Iterable[Commitment]) -> Decimal:
        return sum((_d(c.amount_usd) for c in items), ZERO)

    # ------------------------------------------------------------ conditions
    def conditions(self) -> list[Check]:
        return [self._profile_current(), self._max_risk(), self._horizon(), self._emergency_fund(),
                self._daily_orders()]

    def _profile_current(self) -> Check:
        p, rule = self.x.profile, self.r.profile_max_age_months
        if p is None:
            return Check(rule_id="profile_current", status="fail", source=rule.source,
                         detail="El cliente no tiene un perfil de riesgo registrado.")
        done = date.fromisoformat(p.questionnaire_date)
        expires = profile_expiry(p, self.r)
        ok = profile_in_force(p, self.r, self.x.today)
        if ok:
            state = f"vence el {expires}."
        elif done > self.x.today:
            state = "la fecha es posterior a hoy, así que no es válida."
        else:
            state = f"venció el {expires}: debe completarlo de nuevo antes de comprar."
        return Check(rule_id="profile_current", status="pass" if ok else "fail", source=rule.source,
                     detail=f"Perfil {p.profile} con cuestionario del {done}; {state}")

    def _max_risk(self) -> Check:
        rule = self.r.max_risk_level
        if self.profile is None:
            return self._no_profile("risk_level", rule.source)
        allowed = rule.value[self.profile]
        ok = self.level <= allowed
        no_beta = _is_stock(self.x.asset) and self.x.beta is None and self.level < self.r.high_volatility_level.value
        return Check(rule_id="risk_level", status="pass" if ok else "fail", source=rule.source,
                     numbers={"level": self.level, "max_level": allowed},
                     detail=f"{self.x.asset.ticker} es de nivel {self.level}; el perfil {self.profile} admite "
                            f"{'' if ok else 'solo '}hasta nivel {allowed}."
                            + (" Sin beta disponible: se usa el nivel del catálogo." if no_beta else ""))

    def _horizon(self) -> Check:
        years, rule = self.x.client.horizon_years, self.r.horizon_min_years
        applies = self.level >= self.r.horizon_from_level.value
        ok = not applies or _d(years) >= rule.value
        detail = (f"Horizonte declarado de {years:g} años; un activo de nivel {self.level} exige {rule.value} o más."
                  if applies else f"No aplica a activos de nivel {self.level}.")
        return Check(rule_id="horizon", status="pass" if ok else "fail", detail=detail, source=rule.source,
                     numbers={"horizon_years": years, "min_years": float(rule.value)} if applies else {})

    def _emergency_fund(self) -> Check:
        rule, has = self.r.emergency_fund_from_level, self.x.client.emergency_fund
        applies = self.level >= rule.value
        detail = (f"No aplica a activos de nivel {self.level}." if not applies else
                  "Declara un fondo de emergencia." if has else
                  f"No declara un fondo de emergencia, necesario para activos de nivel {self.level}.")
        return Check(rule_id="emergency_fund", status="pass" if has or not applies else "fail", detail=detail,
                     source=rule.source)

    def _daily_orders(self) -> Check:
        done, rule = len(self.x.bought_today), self.r.max_daily_buys
        ok = done < rule.value
        return Check(rule_id="daily_orders", status="pass" if ok else "fail", source=rule.source,
                     numbers={"orders_today": done, "max_orders": rule.value},
                     detail=f"Lleva {done} órdenes de compra hoy; el máximo es {rule.value}.")

    def vulnerable(self) -> Check:
        c, rule = self.x.client, self.r.vulnerable_over_age
        why = [text for hit, text in (
            (c.age > rule.value, f"tiene {c.age} años"),
            (c.experience == "ninguna", "no tiene experiencia en inversiones"),
            (c.income_source == "pension", "su principal ingreso es una pensión")) if hit]
        review = bool(why) and self.level >= self.r.vulnerable_from_level.value
        return Check(rule_id="vulnerable_review", status="review" if review else "pass", source=rule.source,
                     detail="No requiere revisión adicional." if not review else
                     f"Cliente vulnerable ({' y '.join(why)}): comprar un activo de nivel {self.level} requiere la "
                     "revisión de un asesor humano.")

    # ------------------------------------------------------------ caps
    def caps(self) -> list[_Cap]:
        return [self._issuer(), self._sector(), self._stock_aggregate(), self._equity_aggregate(),
                self._order_limit(), self._order_splitting(), self._buying_power()]

    def _no_profile(self, rule_id: str, source: Source) -> Check:
        return Check(rule_id=rule_id, status="not_evaluated", source=source,
                     detail="No se puede evaluar sin un perfil de riesgo.")

    def _unknown(self, rule_id: str, source: Source) -> Check | None:
        """The check to report when the data this cap needs is missing, else None."""
        if self.unpriced:
            return Check(rule_id=rule_id, status="not_evaluated", source=source,
                         detail=f"Falta el precio de mercado de {', '.join(self.unpriced)} para valorar la cartera.")
        return self._no_price(rule_id, source)

    def _no_price(self, rule_id: str, source: Source) -> Check | None:
        if not self.order or self.price is not None:
            return None
        return Check(rule_id=rule_id, status="not_evaluated", source=source,
                     detail=f"Falta el precio de mercado de {self.x.asset.ticker}.")

    def _fits(self, room: Decimal) -> bool:
        return self.amount <= room if self.amount is not None else room > 0      # no amount: is there any room?

    def _share(self, rule_id: str, source: Source, label: str, limit: Decimal | None, applies: bool,
               members: Callable[[Company], bool], skipped: str) -> _Cap:
        """A limit on the share of the portfolio held in `members` after the purchase."""
        if self.profile is None:
            return _Cap(self._no_profile(rule_id, source), None)
        if not applies or limit is None:
            return _Cap(Check(rule_id=rule_id, status="pass", detail=skipped, source=source), None)
        if unknown := self._unknown(rule_id, source):
            return _Cap(unknown, None)
        now = self._exposure(members)
        after = now + (self.amount or ZERO)
        cap = self.total * limit / 100
        ok = self._fits(cap - now)
        warn = ok and after > cap * self.r.warn_at_pct_of_limit.value / 100
        pct = _pct(after, self.total)
        when = " después de la compra" if self.amount else ""
        detail = f"{label}: {pct:.2f}% de la cartera{when}; límite {limit}%."
        if warn:
            detail += f" Supera el {self.r.warn_at_pct_of_limit.value}% de su límite."
        return _Cap(Check(rule_id=rule_id, status="warn" if warn else "pass" if ok else "fail", detail=detail,
                          numbers={"pct_after": round(float(pct), 4), "limit_pct": float(limit)}, source=source),
                    cap - now)

    def _issuer(self) -> _Cap:
        a, stock = self.x.asset, _is_stock(self.x.asset)
        rule = self.r.issuer_stock_pct if stock else self.r.issuer_etf_pct
        if a.treasury_etf:
            source = self.r.treasury_etf_unlimited.source
            return _Cap(Check(rule_id="issuer_concentration", status="pass", source=source,
                              detail="Los ETF de bonos del Tesoro no tienen límite de concentración."), None)
        return self._share("issuer_concentration", rule.source, a.ticker, self._limit(rule.value), True,
                           lambda h: h.ticker == a.ticker, "")

    def _limit(self, by_profile: dict) -> Decimal | None:
        return by_profile.get(self.profile) if self.profile else None

    def _sector(self) -> _Cap:
        a, rule = self.x.asset, self.r.sector_pct
        return self._share("sector_concentration", rule.source, f"Acciones del sector {a.sector}",
                           self._limit(rule.value), _is_stock(a), lambda h: _is_stock(h) and h.sector == a.sector,
                           "No aplica: el límite por sector es para acciones, en perfiles que las admiten.")

    def _stock_aggregate(self) -> _Cap:
        rule = self.r.stock_aggregate_pct
        return self._share("stock_aggregate", rule.source, "Acciones individuales en conjunto",
                           self._limit(rule.value), _is_stock(self.x.asset), _is_stock,
                           "No aplica a este activo o perfil.")

    def _equity_aggregate(self) -> _Cap:
        rule, a = self.r.equity_aggregate_pct, self.x.asset
        cap = self._share("equity_aggregate", rule.source, "Renta variable en conjunto", self._limit(rule.value),
                          _is_equity(a), _is_equity, "No aplica a este activo o perfil.")
        return _Cap(self._with_reference(cap.check), cap.room)

    def _with_reference(self, check: Check) -> Check:
        """Growth profiles have no hard equity limit, only a reference range: report it, never block on it."""
        rule = {"moderado": self.r.reference_equity_moderado_pct,
                "agresivo": self.r.reference_equity_agresivo_pct}.get(self.profile)
        if rule is None or self.total is None or not _is_equity(self.x.asset):
            return check
        low, high = rule.value
        pct = _pct(self._exposure(_is_equity) + (self.amount or ZERO), self.total)
        return Check(rule_id=check.rule_id, status="pass", source=rule.source,
                     detail=f"Renta variable en conjunto: {pct:.2f}% de la cartera. Referencia orientativa del "
                            f"perfil {self.profile}: {low}% a {high}%. No es un límite.",
                     numbers={"pct_after": round(float(pct), 4), "reference_low": float(low),
                              "reference_high": float(high)})

    def _order_cap(self) -> Decimal:
        return min(self.r.order_max_usd.value, self.total * self.r.order_max_pct.value / 100)

    def _order_limit(self) -> _Cap:
        rule = self.r.order_max_usd
        if unknown := self._unknown("order_limit", rule.source):
            return _Cap(unknown, None)
        cap = self._order_cap()
        detail = (f"Monto máximo por orden: {_usd(cap)} (el menor entre {_usd(rule.value)} y el "
                  f"{self.r.order_max_pct.value}% de la cartera).")
        if self.amount is not None:
            detail = f"Orden de {_usd(self.amount)}. " + detail
        return _Cap(Check(rule_id="order_limit", status="pass" if self._fits(cap) else "fail", detail=detail,
                          source=rule.source, numbers=self._money(limit=cap)), cap)

    def _order_splitting(self) -> _Cap:
        source, ticker = self.r.order_splitting.source, self.x.asset.ticker
        before = self._sum(c for c in self.x.bought_today if c.asset.ticker == ticker)
        if before == 0:
            return _Cap(Check(rule_id="order_splitting", status="pass", source=source,
                              detail=f"No hay otras compras de {ticker} hoy."), None)
        if unknown := self._unknown("order_splitting", source):
            return _Cap(unknown, None)
        cap = self._order_cap()
        room = cap - before
        return _Cap(Check(rule_id="order_splitting", status="pass" if self._fits(room) else "fail", source=source,
                          detail=f"Hoy ya compró {_usd(before)} de {ticker}. Sumadas, las compras del día no pueden "
                                 f"superar el máximo por orden, {_usd(cap)}.",
                          numbers=self._money(limit=cap, bought_today=before)), room)

    def _buying_power(self) -> _Cap:
        x, source = self.x, self.r.buying_power.source
        if self.order and x.buying_power_usd is None:
            return _Cap(Check(rule_id="buying_power", status="not_evaluated", source=source,
                              detail="No se pudo consultar el poder de compra de la cuenta."), None)
        if unknown := self._no_price("buying_power", source):
            return _Cap(unknown, None)
        committed = self._sum(x.committed)
        room = _d(x.cash_usd) - committed
        if x.buying_power_usd is not None:
            room = min(room, _d(x.buying_power_usd))
        room = max(room, ZERO)
        detail = f"Disponible para comprar: {_usd(room)}"
        detail += f", después de reservar {_usd(committed)} de órdenes en curso." if committed else "."
        return _Cap(Check(rule_id="buying_power", status="pass" if self._fits(room) else "fail", detail=detail,
                          source=source, numbers=self._money(available=room)), room)

    def _money(self, **values: Decimal) -> dict[str, float | None]:
        return {"amount_usd": float(self.amount) if self.amount is not None else None,
                **{k: float(v) for k, v in values.items()}}


ORDER = ("profile_current", "risk_level", "horizon", "emergency_fund", "issuer_concentration", "sector_concentration",
         "stock_aggregate", "equity_aggregate", "order_limit", "order_splitting", "daily_orders", "buying_power",
         "vulnerable_review")


def _verdict(checks: list[Check]) -> Verdict:
    by_status = {c.status for c in checks}
    if any(c.rule_id == "profile_current" and c.status == "fail" for c in checks):
        return "cannot_evaluate"         # without a profile in force there is nothing to judge against
    if "fail" in by_status:
        return "not_suitable"
    if "not_evaluated" in by_status:
        return "cannot_evaluate"
    return "needs_human_review" if "review" in by_status else "suitable"


def evaluate(x: PolicyInput, rules: PolicyRules) -> SuitabilityResult:
    """Apply every rule to a purchase (or to an asset, without an amount). Only `suitable` may become an order."""
    e = _Evaluation(x, rules)
    conditions, caps = e.conditions(), e.caps()
    checks = sorted([*conditions, *(c.check for c in caps), e.vulnerable()], key=lambda c: ORDER.index(c.rule_id))

    blocked = next((c.rule_id for c in checks if c.status == "fail" and c in conditions), None)
    room: Decimal | None = None
    binding = blocked
    if blocked:
        room = ZERO
    elif not any(c.check.status == "not_evaluated" for c in caps):
        tightest = min((c for c in caps if c.room is not None), key=lambda c: c.room)
        room, binding = max(tightest.room, ZERO), tightest.check.rule_id

    after = None
    if e.amount is not None and e.total is not None and e.total > 0:
        after = round(float(_pct(e._exposure(lambda a: a.ticker == x.asset.ticker) + e.amount, e.total)), 4)
    return SuitabilityResult(
        verdict=_verdict(checks), ticker=x.asset.ticker, risk_level=e.level, risk_basis=e.basis, checks=checks,
        max_amount_usd=float(room.quantize(CENT, ROUND_DOWN)) if room is not None else None,
        max_qty=int(room // e.price) if room is not None and e.price is not None else None,
        binding_rule=binding, pct_portfolio_after=after, profile_version=x.profile.version if x.profile else None,
        rules_version=rules.rules_version, estimated=e.estimated,
    )
