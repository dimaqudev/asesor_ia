"""Client, suitability, order, trend and calculator tools.

None takes a client_id: the client is the session's (TurnContext). Prices come from the MarketGateway, suitability
from the policy engine, arithmetic from the calculator: the model only chooses what to ask and explains the result.
"""
from __future__ import annotations

import math
from typing import Annotated, Literal

from agent_framework import FunctionTool, tool
from pydantic import Field

from advisor.context import current
from advisor.errors import tool_error
from advisor.market import MarketError, MarketGateway, MarketUnavailable
from advisor.orders import BENCHMARK, build_input, evaluate_traced
from advisor.policy import PolicyRules, SuitabilityResult
from advisor.tools.calculator import CalcError, Operation, calculate
from advisor.tools.knowledge import Ticker, repo_error
from advisor.tools.trend import TrendError, analyze
from knowledge.repo import RepoError
from ops.store import OpsStore

MARKET_DOWN = "Datos de mercado no disponibles; las órdenes están deshabilitadas temporalmente."


def _market_down(e: Exception) -> dict:
    current().degraded.add("market")
    if isinstance(e, MarketError):
        return tool_error("market_error", f"Alpaca respondió con un error: {e}")
    return tool_error("market_unavailable", MARKET_DOWN)


def _suitability_view(r: SuitabilityResult, notes: list[str]) -> dict:
    ev = current().evidence
    checks = [{"regla": c.rule_id, "estado": c.status, "detalle": c.detail, "cifras": c.numbers,
               "cita": ev.add("P", {"doc": c.source.doc, "section": c.source.section, "label": c.source.label,
                                   "quote": c.source.quote})} for c in r.checks]
    return {"veredicto": r.verdict, "ticker": r.ticker, "nivel_riesgo": r.risk_level, "base_nivel": r.risk_basis,
            "monto_maximo_usd": r.max_amount_usd, "acciones_maximas": r.max_qty, "regla_que_limita": r.binding_rule,
            "pct_cartera_despues": r.pct_portfolio_after, "estimado": r.estimated, "version_reglas": r.rules_version,
            "checks": checks, "notas": notes}


async def _valued_positions(store: OpsStore, gateway: MarketGateway, cid: str) -> tuple[list[dict], float]:
    """Positions at market price (or at cost when there is no price) -> (positions, their total value)."""
    ctx = current()
    positions, total = [], 0.0
    for p in store.clients.positions(cid):
        price, source, cite = p.avg_cost, "costo_promedio", None
        try:
            q = await gateway.quote(p.ticker)
            price, source = q.price, q.source
            cite = ctx.evidence.add("M", {"ticker": q.ticker, "price": q.price, "source": q.source, "as_of": q.as_of})
        except (MarketUnavailable, MarketError):
            ctx.degraded.add("market")
        value = round(p.qty * price, 2)
        total += value
        positions.append({"ticker": p.ticker, "cantidad": p.qty, "precio": price, "fuente_precio": source,
                          "valor_usd": value, "costo_promedio": p.avg_cost, "cita": cite})
    return positions, total


async def _profile(store: OpsStore, gateway: MarketGateway) -> dict:
    cid = current().client_id
    client, profile = store.clients.get(cid), store.clients.profile(cid)
    positions, total = await _valued_positions(store, gateway, cid)
    cash = store.clients.cash(cid)
    total += cash
    for pos in positions:
        pos["pct_cartera"] = round(pos["valor_usd"] / total * 100, 2) if total else None
    pending = [{"ticker": t.ticker, "cantidad": t.qty, "estado": t.status, "monto_estimado_usd": t.est_amount}
               for t in store.orders.committed(cid)]
    return {
        "cliente": {"alias": client.alias, "edad": client.age, "experiencia": client.experience,
                    "fuente_ingresos": client.income_source, "fondo_emergencia": client.emergency_fund,
                    "horizonte_anios": client.horizon_years},
        "perfil": None if profile is None else {"perfil": profile.profile, "puntaje": profile.score,
                                                "fecha_cuestionario": profile.questionnaire_date,
                                                "version": profile.version},
        "cartera": positions, "efectivo_usd": cash, "valor_total_usd": round(total, 2),
        "compras_en_curso": pending,
        "nota": "La vigencia del perfil y la idoneidad las decide evaluar_idoneidad, no esta herramienta.",
    }


async def _suitability(store: OpsStore, repo, gateway: MarketGateway, rules: PolicyRules, ticker: str,
                       monto_usd: float | None) -> dict:
    ctx = current()
    try:
        pc = await build_input(store, repo, gateway, ctx.client_id, ticker.upper(), None, "analysis")
        qty = None
        if monto_usd and pc.input.price_usd:
            qty = max(1, math.floor(monto_usd / pc.input.price_usd))
            pc.input = pc.input.model_copy(update={"qty": qty})
        r = evaluate_traced(pc.input, rules)
    except RepoError as e:
        return repo_error(e)
    if pc.notes:
        ctx.degraded.add("market")
    view = _suitability_view(r, pc.notes)
    if qty:
        view["cantidad_evaluada"] = qty
    return view


def _order_arguments_error(tipo: str, precio_limite: float | None) -> dict | None:
    if tipo == "limit" and precio_limite is None:
        return tool_error("invalid_argument", "una orden limit necesita precio_limite")
    if tipo == "market" and precio_limite is not None:
        return tool_error("invalid_argument", "una orden a mercado no lleva precio_limite")
    return None


async def _prepare(store: OpsStore, repo, gateway: MarketGateway, rules: PolicyRules, ticker: str, cantidad: int,
                   tipo: str, precio_limite: float | None) -> dict:
    ctx = current()
    if not gateway.available:
        ctx.degraded.add("market")
        return tool_error("market_unavailable", MARKET_DOWN)
    bad = _order_arguments_error(tipo, precio_limite)
    if bad:
        return bad
    try:
        pc = await build_input(store, repo, gateway, ctx.client_id, ticker.upper(), cantidad, "order", precio_limite)
        r = evaluate_traced(pc.input, rules)
    except RepoError as e:
        return repo_error(e)
    if pc.notes:
        ctx.degraded.add("market")
    view = _suitability_view(r, pc.notes)
    if r.verdict != "suitable":
        return {"status": "sin_ticket", "mensaje": "No se creó ninguna orden: la compra no cumple las reglas "
                "(o no se pudo evaluar). Explica las reglas fallidas y, si aplica, ofrece una alternativa "
                "idónea o la cantidad máxima.", **view}
    return _ticket(store, pc, r, view, ticker.upper(), cantidad, tipo, precio_limite)


def _ticket(store: OpsStore, pc, r: SuitabilityResult, view: dict, ticker: str, cantidad: int, tipo: str,
            precio_limite: float | None) -> dict:
    """Create the 5-minute ticket of a suitable order and hand the model the exact place_stock_order arguments."""
    ctx = current()
    price = pc.input.price_usd
    ticket = store.orders.create_ticket(ctx.session_id, ctx.client_id, ticker, cantidad, "buy", tipo,
                                        est_price=price, est_amount=round(price * cantidad, 2),
                                        checks=r.model_dump(mode="json"))
    q = pc.quote
    cite = ctx.evidence.add("M", {"ticker": q.ticker, "price": q.price, "source": q.source,
                                  "as_of": q.as_of}) if q else None
    args = {"symbol": ticket.ticker, "side": "buy", "qty": f"{cantidad:d}", "type": tipo,
            "time_in_force": "day", "client_order_id": ticket.ticket_id}
    if tipo == "limit":
        args["limit_price"] = f"{precio_limite}"
    return {"status": "ticket_creado", "ticket_id": ticket.ticket_id, "vence": ticket.expires_at,
            "precio_estimado": price, "fuente_precio": q.source if q else "limite",
            "fecha_precio": q.as_of if q else None, "cita_precio": cite,
            "monto_estimado_usd": ticket.est_amount, **view,
            "siguiente_paso": {"tool": "place_stock_order", "argumentos": args,
                               "nota": "Llama place_stock_order con estos argumentos exactos. El usuario "
                                       "confirmará en la interfaz; tú no puedes confirmar por él."}}


async def _trend(repo, gateway: MarketGateway, ticker: str) -> dict:
    try:
        asset = repo.company(ticker.upper())
        bars = await gateway.bars(asset.ticker)
        bench = await gateway.bars(BENCHMARK) if asset.ticker != BENCHMARK else None
    except RepoError as e:
        return repo_error(e)
    except (MarketUnavailable, MarketError) as e:
        return _market_down(e)
    try:
        out = analyze(asset.ticker, bars, bench, BENCHMARK)
    except TrendError as e:
        return tool_error("no_data", str(e))
    out["cita"] = current().evidence.add("M", {"ticker": asset.ticker, "tool": "get_stock_bars",
                                               "from": out["desde"], "to": out["hasta"]})
    return out


def make_client_tools(store: OpsStore, repo, gateway: MarketGateway, rules: PolicyRules) -> list[FunctionTool]:
    @tool(name="obtener_perfil_cliente")
    async def obtener_perfil_cliente() -> dict:
        """Perfil de riesgo vigente del cliente de esta sesión, su situación declarada, su cartera valorada a precio
        de mercado (o a costo si no hay precio), efectivo y compras en curso. No recibe argumentos."""
        return await _profile(store, gateway)

    @tool(name="evaluar_idoneidad")
    async def evaluar_idoneidad(
        ticker: Ticker,
        monto_usd: Annotated[float | None, Field(gt=0, description="Monto de compra a evaluar, opcional")] = None,
    ) -> dict:
        """Evalúa con las reglas de las políticas si un activo es idóneo para el cliente de esta sesión y hasta qué
        monto. Devuelve el veredicto del motor de idoneidad, cada regla con su estado y cita [P#], y el máximo
        comprable. El veredicto es del motor: explícalo, no lo cambies."""
        return await _suitability(store, repo, gateway, rules, ticker, monto_usd)

    @tool(name="preparar_orden")
    async def preparar_orden(
        ticker: Ticker,
        cantidad: Annotated[int, Field(gt=0, description="Número entero de acciones a comprar")],
        tipo: Literal["market", "limit"] = "market",
        precio_limite: Annotated[float | None, Field(gt=0, description="Solo para tipo limit")] = None,
    ) -> dict:
        """Prepara una orden de COMPRA para el cliente de esta sesión: consulta precio y cuenta, aplica todas las
        reglas de idoneidad y, solo si es idónea, crea un ticket que vence en 5 minutos. Devuelve los argumentos
        exactos para place_stock_order. Si no es idónea, no hay ticket: explica las reglas fallidas."""
        return await _prepare(store, repo, gateway, rules, ticker, cantidad, tipo, precio_limite)

    @tool(name="analizar_tendencia")
    async def analizar_tendencia(ticker: Ticker) -> dict:
        """Tendencia de precio de un activo con barras diarias de Alpaca: retornos a 1, 3 y 6 meses, SMA50, SMA200,
        volatilidad anual y beta contra IVV, con fechas y cita [M#]. Es historia, no predicción."""
        return await _trend(repo, gateway, ticker)

    @tool(name="calculadora_financiera")
    def calculadora_financiera(
        operacion: Operation,
        precio: float | None = None, cantidad: float | None = None, monto: float | None = None,
        total_cartera: float | None = None, valor_inicial: float | None = None, valor_final: float | None = None,
        anios: float | None = None, tasa_anual_pct: float | None = None, valor_presente: float | None = None,
        aporte_anual: float | None = None,
        pesos: Annotated[dict[str, float] | None, Field(description="Para asignacion: {activo: %}")] = None,
    ) -> dict:
        """Cálculos financieros exactos con su fórmula. Parámetros por operación:
        monto_orden(precio, cantidad) · pct_cartera(monto, total_cartera) · max_acciones(monto, precio) ·
        retorno(valor_inicial, valor_final) · cagr(valor_inicial, valor_final, anios) · asignacion(monto, pesos) ·
        valor_futuro(valor_presente, tasa_anual_pct, anios, aporte_anual?). No hagas cuentas de memoria."""
        try:
            return calculate(operacion, precio=precio, cantidad=cantidad, monto=monto, total_cartera=total_cartera,
                             valor_inicial=valor_inicial, valor_final=valor_final, anios=anios,
                             tasa_anual_pct=tasa_anual_pct, valor_presente=valor_presente, aporte_anual=aporte_anual,
                             pesos=pesos)
        except CalcError as e:
            return tool_error("invalid_argument", str(e))

    return [obtener_perfil_cliente, evaluar_idoneidad, preparar_orden, analizar_tendencia, calculadora_financiera]
