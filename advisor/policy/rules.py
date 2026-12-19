"""Typed view of config/policy_rules.yaml: each policy number next to the sentence that states it.

Values are Decimal, so a purchase exactly at a limit is judged exactly: with floats, 0.1 * total may land on either
side of it. Unknown or missing parameters fail at load time.
"""
from __future__ import annotations

from decimal import Decimal
from functools import lru_cache
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict

from common.hashing import stable_hash
from common.paths import ROOT

RULES_YAML = ROOT / "config" / "policy_rules.yaml"
ProfileName = Literal["conservador", "moderado", "agresivo"]
ByProfile = dict[ProfileName, Decimal]      # a missing profile means that the policy states no limit for it
DOC_LABELS = {"reglas_idoneidad": "Reglas de Idoneidad", "politica_perfiles_riesgo": "Política de Perfiles de Riesgo",
              "politica_limites_concentracion": "Política de Límites de Concentración"}


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Source(_Strict):
    doc: Literal["reglas_idoneidad", "politica_perfiles_riesgo", "politica_limites_concentracion"]
    section: str
    quote: str

    @property
    def label(self) -> str:
        return f"{DOC_LABELS[self.doc]} §{self.section}"


class Param[T](_Strict):
    value: T
    source: Source


class PolicyRules(_Strict):
    version: str
    profile_max_age_months: Param[int]
    max_risk_level: Param[dict[ProfileName, int]]
    high_volatility_beta: Param[Decimal]
    high_volatility_level: Param[int]
    horizon_min_years: Param[Decimal]
    horizon_from_level: Param[int]
    emergency_fund_from_level: Param[int]
    issuer_stock_pct: Param[ByProfile]
    issuer_etf_pct: Param[ByProfile]
    treasury_etf_unlimited: Param[Literal[True]]
    sector_pct: Param[ByProfile]
    stock_aggregate_pct: Param[ByProfile]
    equity_aggregate_pct: Param[ByProfile]
    reference_equity_moderado_pct: Param[tuple[Decimal, Decimal]]
    reference_equity_agresivo_pct: Param[tuple[Decimal, Decimal]]
    warn_at_pct_of_limit: Param[Decimal]
    order_max_usd: Param[Decimal]
    order_max_pct: Param[Decimal]
    order_splitting: Param[Literal[True]]
    max_daily_buys: Param[int]
    buying_power: Param[Literal[True]]
    vulnerable_over_age: Param[int]
    vulnerable_from_level: Param[int]

    @property
    def rules_version(self) -> str:
        """Policy version plus a hash of the values, so a stored verdict names the exact rules that produced it."""
        return f"{self.version}+{stable_hash(self.model_dump(mode='json'), 8)}"


@lru_cache(maxsize=4)
def load_rules(path: Path = RULES_YAML) -> PolicyRules:
    return PolicyRules.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
