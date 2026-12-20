"""Financial calculator: arithmetic the LLM must not do in its head. Every result comes with its formula, so the
answer can show how a number was obtained and a reviewer can redo it.

Pure: no I/O, no clock. Invalid inputs raise CalcError, which the tool turns into a ToolError.
"""
from __future__ import annotations

import math
from typing import Literal

Operation = Literal["monto_orden", "pct_cartera", "max_acciones", "retorno", "cagr", "asignacion", "valor_futuro"]
OPERATIONS: tuple[str, ...] = Operation.__args__


class CalcError(ValueError):
    """Missing or invalid input for an operation (message in Spanish, for the LLM)."""


def _need(params: dict, *names: str) -> list[float]:
    missing = [n for n in names if params.get(n) is None]
    if missing:
        raise CalcError(f"faltan parámetros: {', '.join(missing)}")
    values = []
    for n in names:
        v = params[n]
        if isinstance(v, bool) or not isinstance(v, int | float) or not math.isfinite(v):
            raise CalcError(f"{n} debe ser un número finito")
        values.append(float(v))
    return values


def _positive(name: str, v: float) -> None:
    if v <= 0:
        raise CalcError(f"{name} debe ser mayor que 0")


def _r(x: float, nd: int = 4) -> float:
    return round(x, nd)


def calculate(operacion: str, **params) -> dict:
    """Run one operation. Returns {operacion, resultado, formula, entradas}; `resultado` may be a dict."""
    if operacion not in OPERATIONS:
        raise CalcError(f"operación desconocida: {operacion}; válidas: {', '.join(OPERATIONS)}")
    p = {k: v for k, v in params.items() if v is not None}
    if operacion == "monto_orden":
        precio, cantidad = _need(p, "precio", "cantidad")
        _positive("precio", precio)
        _positive("cantidad", cantidad)
        res, formula = _r(precio * cantidad, 2), "monto = precio × cantidad"
    elif operacion == "pct_cartera":
        monto, total = _need(p, "monto", "total_cartera")
        _positive("total_cartera", total)
        res, formula = _r(monto / total * 100), "% = monto / total_cartera × 100"
    elif operacion == "max_acciones":
        monto, precio = _need(p, "monto", "precio")
        _positive("precio", precio)
        if monto < 0:
            raise CalcError("monto no puede ser negativo")
        res, formula = math.floor(monto / precio + 1e-9), "acciones = piso(monto / precio)"
    elif operacion == "retorno":
        ini, fin = _need(p, "valor_inicial", "valor_final")
        _positive("valor_inicial", ini)
        res, formula = _r((fin / ini - 1) * 100), "retorno % = (valor_final / valor_inicial − 1) × 100"
    elif operacion == "cagr":
        ini, fin, anios = _need(p, "valor_inicial", "valor_final", "anios")
        _positive("valor_inicial", ini)
        _positive("anios", anios)
        if fin < 0:
            raise CalcError("valor_final no puede ser negativo")
        res = _r(((fin / ini) ** (1 / anios) - 1) * 100)
        formula = "CAGR % = ((valor_final / valor_inicial)^(1 / años) − 1) × 100"
    elif operacion == "asignacion":
        (total,) = _need(p, "monto")
        _positive("monto", total)
        pesos = p.get("pesos")
        if not isinstance(pesos, dict) or not pesos:
            raise CalcError("pesos debe ser un objeto {activo: porcentaje}, p. ej. {\"AGG\": 60, \"IVV\": 40}")
        bad = [k for k, v in pesos.items() if isinstance(v, bool) or not isinstance(v, int | float) or v < 0]
        if bad:
            raise CalcError(f"pesos inválidos para: {', '.join(bad)}")
        s = sum(pesos.values())
        if abs(s - 100) > 0.01:
            raise CalcError(f"los pesos deben sumar 100, suman {s:g}")
        res = {k: _r(total * v / 100, 2) for k, v in pesos.items()}
        formula = "monto_activo = monto × peso / 100"
    else:  # valor_futuro
        vp, tasa, anios = _need(p, "valor_presente", "tasa_anual_pct", "anios")
        aporte = _need(p, "aporte_anual")[0] if p.get("aporte_anual") is not None else 0.0
        if anios < 0:
            raise CalcError("anios no puede ser negativo")
        if tasa <= -100:
            raise CalcError("tasa_anual_pct debe ser mayor que −100")
        r = tasa / 100
        growth = (1 + r) ** anios
        annuity = aporte * anios if r == 0 else aporte * (growth - 1) / r
        res = _r(vp * growth + annuity, 2)
        formula = "VF = VP × (1 + r)^n + aporte × ((1 + r)^n − 1) / r   (aportes al final de cada año)"
    return {"operacion": operacion, "resultado": res, "formula": formula, "entradas": p}
