"""Price trend from daily bars, computed in code so the bars never pass through the model's context.

Windows in trading days: 1 month = 21, 3 months = 63, 6 months = 126; volatility annualised with √252 over the last
year of daily simple returns; beta against the benchmark (IVV) over the dates both series share, last year at most.
A window without enough history is None plus a note, never a number from a shorter window.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

WINDOWS = {"1m": 21, "3m": 63, "6m": 126}
SMAS = (50, 200)
YEAR = 252
MIN_BETA_POINTS = 60


class TrendError(ValueError):
    """Not enough or invalid data (message in Spanish, for the LLM)."""


@dataclass(frozen=True)
class Bar:
    date: str      # YYYY-MM-DD
    close: float


def _clean(bars: list[Bar]) -> list[Bar]:
    by_date = {b.date: b for b in bars if b.close and math.isfinite(b.close) and b.close > 0}
    return [by_date[d] for d in sorted(by_date)]


def _returns(closes: list[float]) -> list[float]:
    return [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes))]


def _std(xs: list[float]) -> float:
    m = sum(xs) / len(xs)
    return math.sqrt(sum((x - m) ** 2 for x in xs) / (len(xs) - 1))


def beta(bars: list[Bar], bench: list[Bar]) -> float | None:
    """Covariance of daily returns with the benchmark over its variance, on shared dates (None if too few)."""
    a, b = {x.date: x.close for x in _clean(bars)}, {x.date: x.close for x in _clean(bench)}
    dates = sorted(set(a) & set(b))[-(YEAR + 1):]
    if len(dates) < MIN_BETA_POINTS + 1:
        return None
    ra, rb = _returns([a[d] for d in dates]), _returns([b[d] for d in dates])
    ma, mb = sum(ra) / len(ra), sum(rb) / len(rb)
    var = sum((x - mb) ** 2 for x in rb)
    if var == 0:
        return None
    return sum((x - ma) * (y - mb) for x, y in zip(ra, rb, strict=True)) / var


def analyze(ticker: str, bars: list[Bar], bench: list[Bar] | None = None, bench_ticker: str = "IVV") -> dict:
    data = _clean(bars)
    if len(data) < 2:
        raise TrendError(f"no hay suficientes barras diarias de {ticker} (se necesitan al menos 2)")
    closes = [b.close for b in data]
    last = data[-1]
    notes: list[str] = []
    returns: dict[str, float | None] = {}
    for label, n in WINDOWS.items():
        if len(closes) > n:
            returns[label] = round((closes[-1] / closes[-1 - n] - 1) * 100, 2)
        else:
            returns[label] = None
            notes.append(f"retorno {label}: historia insuficiente ({len(closes)} barras)")
    smas: dict[str, float | None] = {}
    for n in SMAS:
        smas[f"sma{n}"] = round(sum(closes[-n:]) / n, 2) if len(closes) >= n else None
        if smas[f"sma{n}"] is None:
            notes.append(f"SMA{n}: historia insuficiente")
    daily = _returns(closes[-(YEAR + 1):])
    vol = round(_std(daily) * math.sqrt(YEAR) * 100, 2) if len(daily) >= 20 else None
    if vol is None:
        notes.append("volatilidad: menos de 20 retornos diarios")
    b = None
    if bench is not None and ticker.upper() != bench_ticker.upper():
        b = beta(data, bench)
        if b is None:
            notes.append(f"beta: menos de {MIN_BETA_POINTS} días en común con {bench_ticker}")
        else:
            b = round(b, 3)
    position = None
    if smas["sma50"] is not None and smas["sma200"] is not None:
        position = "sma50_sobre_sma200" if smas["sma50"] > smas["sma200"] else "sma50_bajo_sma200"
    return {
        "ticker": ticker.upper(), "desde": data[0].date, "hasta": last.date, "ultimo_cierre": last.close,
        "retornos_pct": returns, **smas, "cruce_medias": position, "volatilidad_anual_pct": vol,
        "beta": b, "beta_contra": bench_ticker if bench is not None else None, "barras": len(data), "notas": notes,
    }
