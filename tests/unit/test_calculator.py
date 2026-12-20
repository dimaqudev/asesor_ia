import pytest

from advisor.tools.calculator import CalcError, calculate


@pytest.mark.parametrize("op,params,expected", [
    ("monto_orden", {"precio": 500.25, "cantidad": 5}, 2501.25),
    ("pct_cartera", {"monto": 2501.25, "total_cartera": 60028.75}, 4.1668),
    ("max_acciones", {"monto": 12005.3, "precio": 500.25}, 23),
    ("max_acciones", {"monto": 1000.0, "precio": 250.0}, 4),          # exact division is not rounded down to 3
    ("retorno", {"valor_inicial": 200, "valor_final": 230}, 15.0),
    ("cagr", {"valor_inicial": 100, "valor_final": 121, "anios": 2}, 10.0),
    ("valor_futuro", {"valor_presente": 1000, "tasa_anual_pct": 10, "anios": 2}, 1210.0),
    ("valor_futuro", {"valor_presente": 0, "tasa_anual_pct": 10, "anios": 2, "aporte_anual": 100}, 210.0),
    ("valor_futuro", {"valor_presente": 100, "tasa_anual_pct": 0, "anios": 3, "aporte_anual": 10}, 130.0),
])
def test_operations_match_hand_values(op, params, expected):
    out = calculate(op, **params)
    assert out["resultado"] == pytest.approx(expected, abs=1e-4)
    assert out["formula"] and out["operacion"] == op


def test_allocation_splits_by_weight():
    out = calculate("asignacion", monto=10_000, pesos={"AGG": 60, "IVV": 40})
    assert out["resultado"] == {"AGG": 6000.0, "IVV": 4000.0}


@pytest.mark.parametrize("op,params", [
    ("monto_orden", {"precio": 10}),                                  # missing cantidad
    ("monto_orden", {"precio": -1, "cantidad": 1}),
    ("pct_cartera", {"monto": 1, "total_cartera": 0}),
    ("max_acciones", {"monto": -5, "precio": 10}),
    ("retorno", {"valor_inicial": 0, "valor_final": 1}),
    ("cagr", {"valor_inicial": 1, "valor_final": 2, "anios": 0}),
    ("asignacion", {"monto": 100, "pesos": {"A": 50, "B": 40}}),       # does not add up to 100
    ("asignacion", {"monto": 100}),
    ("valor_futuro", {"valor_presente": 1, "tasa_anual_pct": -100, "anios": 1}),
    ("monto_orden", {"precio": float("nan"), "cantidad": 1}),
    ("monto_orden", {"precio": True, "cantidad": 1}),
    ("raiz", {}),
])
def test_invalid_inputs_raise(op, params):
    with pytest.raises(CalcError):
        calculate(op, **params)
