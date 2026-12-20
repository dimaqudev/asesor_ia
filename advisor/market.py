"""MarketGateway: the one module that reads Alpaca's answers (quotes, bars, account, orders).

Prices never come from the LLM: preparar_orden, evaluar_idoneidad and analizar_tendencia ask this gateway, which calls
the same Alpaca MCP connection the agent uses (`MCPStdioTool.call_tool`). Each call is reported to `on_call`, so it
lands in the tool log like any tool the model calls.

Output format (alpaca-mcp-server 2.4.x): raw Alpaca REST JSON inside a trust envelope
`{"_alpaca_mcp_security": {...}, "data": <payload>}`; failures are `{"error": {"message", "timeout"?}}`.

Circuit breaker: after FAILURES_TO_OPEN consecutive transport failures the gateway answers MarketUnavailable without
calling for COOLDOWN seconds, so a dead Alpaca costs one timeout per turn at most, not one per tool (G10).
Orders are never retried here: a timeout after sending means "state unknown", reported as such (SPEC-advisor-agent).
"""
from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from advisor.tools.trend import Bar
from common import tracing

Caller = Callable[[str, dict], Awaitable[Any]]           # (tool name, arguments) -> raw MCP result
OnCall = Callable[[str, dict, Any, float, str | None], None]  # (tool, args, parsed result, ms, error)

SECURITY_KEY = "_alpaca_mcp_security"
FEED = "iex"                  # the free (paper) data plan rejects recent SIP data with 403
FAILURES_TO_OPEN = 3
COOLDOWN = timedelta(seconds=60)
CALL_TIMEOUT_S = 20.0


class MarketUnavailable(RuntimeError):
    """Alpaca does not answer (process down, timeout, breaker open). Market data and orders are disabled."""


class MarketError(RuntimeError):
    """Alpaca answered with an error, or with something this module cannot read."""

    def __init__(self, message: str, *, timeout: bool = False):
        super().__init__(message)
        self.timeout = timeout


@dataclass(frozen=True)
class Quote:
    ticker: str
    price: float
    source: str               # "ask" | "last_close"
    as_of: str | None
    bid: float | None = None
    ask: float | None = None


@dataclass(frozen=True)
class Account:
    cash: float | None
    buying_power: float | None
    status: str | None


@dataclass(frozen=True)
class OrderView:
    order_id: str | None
    client_order_id: str | None
    status: str
    symbol: str | None
    qty: float | None
    filled_qty: float | None
    filled_avg_price: float | None
    submitted_at: str | None = None


def _num(v: Any) -> float | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        x = float(v)
    except (TypeError, ValueError):
        return None
    return x if x == x and x not in (float("inf"), float("-inf")) else None


def payload(raw: Any) -> Any:
    """MCP result (list of Content, text or dict) -> the Alpaca payload, without the trust envelope."""
    if isinstance(raw, list):                         # MAF list[Content]
        texts = [getattr(c, "text", None) for c in raw]
        raw = "\n".join(t for t in texts if t)
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError as e:
            raise MarketError(f"respuesta no JSON de Alpaca: {raw[:200]}") from e
    if isinstance(raw, dict) and SECURITY_KEY in raw:
        raw = raw.get("data")
        if isinstance(raw, dict) and set(raw) == {"text"}:
            return payload(raw["text"])
    if isinstance(raw, dict) and isinstance(raw.get("error"), dict | str):
        err = raw["error"]
        msg = err.get("message", str(err)) if isinstance(err, dict) else err
        raise MarketError(str(msg), timeout=bool(isinstance(err, dict) and err.get("timeout")))
    return raw


def _by_symbol(data: Any, key: str, ticker: str) -> Any:
    block = data.get(key) if isinstance(data, dict) else None
    if isinstance(block, dict):
        return block.get(ticker) or block.get(ticker.upper())
    return block


def parse_order(data: Any) -> OrderView:
    if not isinstance(data, dict) or not data.get("status"):
        raise MarketError("la respuesta de la orden no trae estado")
    return OrderView(order_id=data.get("id"), client_order_id=data.get("client_order_id"),
                     status=str(data["status"]), symbol=data.get("symbol"), qty=_num(data.get("qty")),
                     filled_qty=_num(data.get("filled_qty")), filled_avg_price=_num(data.get("filled_avg_price")),
                     submitted_at=data.get("submitted_at"))


class MarketGateway:
    def __init__(self, call: Caller | None, *, on_call: OnCall | None = None,
                 clock: Callable[[], datetime] = lambda: datetime.now(UTC), timeout_s: float = CALL_TIMEOUT_S):
        self._call, self.on_call, self.clock, self.timeout_s = call, on_call, clock, timeout_s
        self._failures = 0
        self._open_until: datetime | None = None

    @property
    def available(self) -> bool:
        if self._call is None:
            return False
        return self._open_until is None or self.clock() >= self._open_until

    def _failed(self) -> None:
        self._failures += 1
        if self._failures >= FAILURES_TO_OPEN:
            self._open_until = self.clock() + COOLDOWN

    async def _invoke(self, tool: str, args: dict, *, count_failure: bool = True) -> Any:
        with tracing.span(f"gateway:{tool}", "tool", inputs=args, breaker_open=not self.available) as sp:
            if not self.available:
                sp.fail("breaker abierto: datos de mercado no disponibles", code="market_unavailable")
                raise MarketUnavailable("datos de mercado no disponibles")
            t0, error, result = time.perf_counter(), None, None
            try:
                raw = await asyncio.wait_for(self._call(tool, args), self.timeout_s)
                result = payload(raw)
                self._failures, self._open_until = 0, None
                sp.outputs(result)
                return result
            except MarketError as e:
                error = f"MarketError: {e}"
                sp.fail(error, e, code="market_timeout" if e.timeout else "market_error")
                raise
            except Exception as e:  # noqa: BLE001 - transport: process gone, timeout, broken pipe
                error = f"{type(e).__name__}: {e}"
                if count_failure:
                    self._failed()
                sp.fail(error, e, code="market_unavailable")
                raise MarketUnavailable("datos de mercado no disponibles") from e
            finally:
                if self.on_call:
                    self.on_call(f"gateway.{tool}", args, result, round((time.perf_counter() - t0) * 1000, 1), error)

    async def bars(self, ticker: str, days: int = 400) -> list[Bar]:
        """Daily closes, oldest first, about `days` calendar days back."""
        data = await self._invoke("get_stock_bars", {"symbols": ticker.upper(), "timeframe": "1Day", "days": days,
                                                     "limit": 10000, "adjustment": "all", "feed": FEED})
        rows = _by_symbol(data, "bars", ticker.upper()) or []
        out = [Bar(date=str(r.get("t", ""))[:10], close=c) for r in rows if (c := _num(r.get("c"))) is not None]
        if not out:
            raise MarketError(f"Alpaca no devolvió barras de {ticker.upper()}")
        return out

    async def quote(self, ticker: str) -> Quote:
        """Buy price: the ask; with no ask (market closed), the last daily close, with its date."""
        t = ticker.upper()
        data = await self._invoke("get_stock_latest_quote", {"symbols": t, "feed": FEED})
        q = _by_symbol(data, "quotes", t) or (data.get("quote") if isinstance(data, dict) else None) or {}
        ask, bid = _num(q.get("ap")), _num(q.get("bp"))
        if ask and ask > 0:
            return Quote(t, ask, "ask", q.get("t"), bid=bid, ask=ask)
        last = (await self.bars(t, days=10))[-1]
        return Quote(t, last.close, "last_close", last.date, bid=bid, ask=ask)

    async def account(self) -> Account:
        data = await self._invoke("get_account_info", {})
        if not isinstance(data, dict):
            raise MarketError("la cuenta de Alpaca no se pudo leer")
        return Account(cash=_num(data.get("cash")), buying_power=_num(data.get("buying_power")),
                       status=data.get("status"))

    async def order(self, order_id: str) -> OrderView:
        return parse_order(await self._invoke("get_order_by_id", {"order_id": order_id}))

    async def clock_status(self) -> dict:
        data = await self._invoke("get_clock", {})
        return data if isinstance(data, dict) else {}
