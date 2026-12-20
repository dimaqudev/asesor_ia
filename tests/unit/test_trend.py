import math
from datetime import date, timedelta

import pytest

from advisor.tools.trend import Bar, TrendError, analyze, beta


def series(closes: list[float], start: date = date(2025, 1, 1)) -> list[Bar]:
    return [Bar((start + timedelta(days=i)).isoformat(), c) for i, c in enumerate(closes)]


def test_returns_and_smas_match_hand_values():
    closes = [100 + i for i in range(260)]          # 100 .. 359
    out = analyze("X", series(closes))
    assert out["ultimo_cierre"] == 359
    assert out["retornos_pct"]["1m"] == round((359 / 338 - 1) * 100, 2)
    assert out["retornos_pct"]["3m"] == round((359 / 296 - 1) * 100, 2)
    assert out["retornos_pct"]["6m"] == round((359 / 233 - 1) * 100, 2)
    assert out["sma50"] == round(sum(closes[-50:]) / 50, 2)
    assert out["sma200"] == round(sum(closes[-200:]) / 200, 2)
    assert out["cruce_medias"] == "sma50_sobre_sma200"


def test_volatility_is_annualised_std_of_daily_returns():
    closes = [100.0]
    for i in range(60):
        closes.append(closes[-1] * (1.01 if i % 2 else 0.99))
    out = analyze("X", series(closes))
    rets = [closes[i] / closes[i - 1] - 1 for i in range(1, len(closes))]
    m = sum(rets) / len(rets)
    expected = math.sqrt(sum((r - m) ** 2 for r in rets) / (len(rets) - 1)) * math.sqrt(252) * 100
    assert out["volatilidad_anual_pct"] == round(expected, 2)


def test_beta_of_a_leveraged_series_is_its_leverage():
    bench = [100.0]
    for i in range(120):
        bench.append(bench[-1] * (1 + (0.01 if i % 3 else -0.012)))
    lev = [100.0]
    for i in range(1, len(bench)):
        lev.append(lev[-1] * (1 + 2 * (bench[i] / bench[i - 1] - 1)))
    assert beta(series(lev), series(bench)) == pytest.approx(2.0, abs=1e-9)
    assert analyze("X", series(lev), series(bench))["beta"] == pytest.approx(2.0, abs=1e-3)


def test_short_history_gives_none_and_notes_never_a_shorter_window():
    out = analyze("X", series([10, 11, 12]))
    assert out["retornos_pct"] == {"1m": None, "3m": None, "6m": None}
    assert out["sma50"] is None and out["volatilidad_anual_pct"] is None
    assert len(out["notas"]) >= 5


def test_beta_needs_shared_dates():
    a = series([100 + i for i in range(100)], date(2025, 1, 1))
    b = series([100 + i for i in range(100)], date(2026, 1, 1))
    assert beta(a, b) is None


def test_invalid_data_raises():
    with pytest.raises(TrendError):
        analyze("X", series([100]))
    with pytest.raises(TrendError):
        analyze("X", series([0, -1, float("nan")]))
