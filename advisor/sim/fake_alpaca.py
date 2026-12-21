"""Fake Alpaca MCP server: same tool names, argument names and output envelope as alpaca-mcp-server 2.4.x.

`call(name, args)` is what the MarketGateway uses; `tools()` gives the FunctionTools the LLM sees (the allowlist,
with place_stock_order requiring approval, as in advisor/mcp_alpaca.py). Order outcomes are scriptable:
  filled    the order fills at the ask
  accepted  the market is closed: Alpaca accepts it and fills later
  error     Alpaca rejects it (e.g. insufficient buying power)
  timeout   the request was sent but no answer came back (the order MAY exist)
`down=True` makes every call fail at the transport level, as when the MCP process does not start (G10).
"""
from __future__ import annotations

import json
import math
import random
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any

from agent_framework import FunctionTool, tool
from pydantic import Field

from advisor.mcp_alpaca import ALPACA_ALLOWLIST

SECURITY_KEY = "_alpaca_mcp_security"
DEFAULT_PRICES = {"AAPL": 230.0, "MSFT": 500.0, "NVDA": 180.0, "BAP": 280.0, "AGG": 100.0, "IEF": 95.25,
                  "TLT": 88.0, "LQD": 110.0, "IVV": 600.0}
VOLS = {"NVDA": 0.035, "AAPL": 0.017, "MSFT": 0.016, "BAP": 0.018, "IVV": 0.011, "AGG": 0.003, "IEF": 0.004,
        "TLT": 0.009, "LQD": 0.005}


def _envelope(tool_name: str, data: Any) -> dict:
    risk = "external_text" if tool_name == "get_news" else "api_structured"
    return {SECURITY_KEY: {"trust": "untrusted_tool_output", "tool_name": tool_name, "risk": risk}, "data": data}


def _trading_days(end: date, n: int) -> list[date]:
    days, d = [], end
    while len(days) < n:
        if d.weekday() < 5:
            days.append(d)
        d -= timedelta(days=1)
    return days[::-1]


class FakeAlpaca:
    def __init__(self, prices: dict[str, float] | None = None, *, order_outcome: str = "filled",
                 market_open: bool = True, buying_power: float = 100_000.0, news: list[dict] | None = None,
                 down: bool = False, today: date | None = None):
        self.prices = dict(prices or DEFAULT_PRICES)
        self.order_outcome, self.market_open, self.buying_power = order_outcome, market_open, buying_power
        self.news = news or []
        self.down = down
        self.today = today or datetime.now(UTC).date()
        self.calls: list[tuple[str, dict]] = []
        self.orders: dict[str, dict] = {}

    # ------------------------------------------------------------------ data
    def bars(self, ticker: str, n: int = 300) -> list[dict]:
        """Deterministic daily closes ending at the current price: a seeded random walk per ticker."""
        rng = random.Random(f"bars:{ticker}")
        vol, drift = VOLS.get(ticker, 0.015), 0.0004
        bench = random.Random("bars:IVV")
        rets = []
        for _ in range(n - 1):
            market = bench.gauss(0, 0.01)
            beta = 1.8 if ticker == "NVDA" else 1.0 if ticker not in ("AGG", "IEF", "TLT", "LQD") else 0.1
            rets.append(drift + (beta * market if ticker != "IVV" else market) + rng.gauss(0, vol * 0.6))
        closes = [1.0]
        for r in rets:
            closes.append(closes[-1] * math.exp(r))
        scale = self.prices[ticker] / closes[-1]
        days = _trading_days(self.today - timedelta(days=1), n)
        return [{"t": f"{d.isoformat()}T05:00:00Z", "o": round(c * scale, 2), "h": round(c * scale * 1.01, 2),
                 "l": round(c * scale * 0.99, 2), "c": round(c * scale, 2), "v": 1000} for d, c in zip(days, closes,
                                                                                                    strict=True)]

    # ------------------------------------------------------------------ transport
    async def call(self, name: str, args: dict) -> dict:
        self.calls.append((name, dict(args)))
        if self.down:
            raise ConnectionError("alpaca-mcp-server is not running")
        if name not in ALPACA_ALLOWLIST:
            return _envelope(name, {"error": {"message": f"unknown tool {name}"}})
        return _envelope(name, getattr(self, f"_{name}")(**args))

    def _symbol(self, symbol: str) -> str:
        return symbol.split(",")[0].strip().upper()

    def _get_stock_latest_quote(self, symbols: str, feed: str | None = None, **_: Any) -> dict:
        t = self._symbol(symbols)
        if t not in self.prices:
            return {"error": {"message": f"symbol not found: {t}"}}
        p = self.prices[t]
        ask = round(p * 1.0005, 2) if self.market_open else 0
        bid = round(p * 0.9995, 2) if self.market_open else 0
        return {"quotes": {t: {"ap": ask, "bp": bid, "as": 1, "bs": 1, "t": datetime.now(UTC).isoformat()}}}

    def _get_stock_bars(self, symbols: str, days: int = 5, limit: int = 1000, **_: Any) -> dict:
        t = self._symbol(symbols)
        if t not in self.prices:
            return {"error": {"message": f"symbol not found: {t}"}}
        n = min(int(days * 252 / 365) + 1, limit)
        return {"bars": {t: self.bars(t)[-n:]}, "next_page_token": None}

    def _get_account_info(self, **_: Any) -> dict:
        return {"status": "ACTIVE", "cash": str(self.buying_power), "buying_power": str(self.buying_power),
                "currency": "USD", "account_number": "PA0FAKE"}

    def _get_all_positions(self, **_: Any) -> list:
        return []

    def _get_clock(self, **_: Any) -> dict:
        return {"is_open": self.market_open, "timestamp": datetime.now(UTC).isoformat()}

    def _get_asset(self, symbol_or_asset_id: str = "", **_: Any) -> dict:
        t = symbol_or_asset_id.upper()
        return {"symbol": t, "tradable": t in self.prices, "fractionable": True, "status": "active"}

    def _get_news(self, symbols: str | None = None, **_: Any) -> dict:
        wanted = {s.strip().upper() for s in (symbols or "").split(",") if s.strip()}
        items = [n for n in self.news if not wanted or wanted & set(n.get("symbols", []))]
        return {"news": items, "next_page_token": None}

    def _place_stock_order(self, symbol: str, side: str, qty: str | None = None, type: str = "market",
                           time_in_force: str = "day", limit_price: str | None = None,
                           client_order_id: str | None = None, **_: Any) -> dict:
        if self.order_outcome == "timeout":
            return {"error": {"message": "Request was sent but timed out waiting for a response. The order MAY "
                                         "have been placed.", "timeout": True}}
        if self.order_outcome == "error":
            return {"error": {"message": "insufficient buying power", "code": 40310000}}
        t = symbol.upper()
        oid = str(uuid.uuid4())
        status = "filled" if self.order_outcome == "filled" and self.market_open else "accepted"
        price = self.prices.get(t)
        order = {"id": oid, "client_order_id": client_order_id or oid, "symbol": t, "side": side, "type": type,
                 "qty": str(qty), "time_in_force": time_in_force, "limit_price": limit_price, "status": status,
                 "filled_qty": str(qty) if status == "filled" else "0",
                 "filled_avg_price": str(round(price * 1.0005, 2)) if status == "filled" and price else None,
                 "submitted_at": datetime.now(UTC).isoformat()}
        self.orders[oid] = order
        return order

    def _get_order_by_id(self, order_id: str, **_: Any) -> dict:
        return self.orders.get(order_id) or {"error": {"message": f"order not found: {order_id}"}}

    def fill(self, order_id: str) -> None:
        """Fill an accepted order (the market opened)."""
        o = self.orders[order_id]
        o.update(status="filled", filled_qty=o["qty"], filled_avg_price=str(self.prices[o["symbol"]]))

    # ------------------------------------------------------------------ what the LLM sees
    def tools(self) -> list[FunctionTool]:
        """The allowlisted Alpaca tools as FunctionTools, so a test agent sees what the real one sees."""
        return [*self._account_tools(), *self._market_tools(), *self._order_tools()]

    async def _out(self, name: str, args: dict) -> str:
        return json.dumps(await self.call(name, {k: v for k, v in args.items() if v is not None}))

    def _account_tools(self) -> list[FunctionTool]:
        out = self._out

        @tool(name="get_account_info", description="Retrieves the current account information.")
        async def get_account_info() -> str:
            return await out("get_account_info", {})

        @tool(name="get_all_positions", description="Retrieves all current positions in the portfolio as JSON.")
        async def get_all_positions() -> str:
            return await out("get_all_positions", {})

        return [get_account_info, get_all_positions]

    def _market_tools(self) -> list[FunctionTool]:
        out = self._out

        @tool(name="get_stock_latest_quote", description="Retrieves the latest quote for one or more stocks.")
        async def get_stock_latest_quote(symbols: str, feed: str | None = None) -> str:
            return await out("get_stock_latest_quote", {"symbols": symbols, "feed": feed})

        @tool(name="get_stock_bars", description="Retrieves historical price bars for stocks.")
        async def get_stock_bars(symbols: str, timeframe: str = "1Day", days: int = 5, limit: int = 1000,
                                 feed: str | None = None) -> str:
            return await out("get_stock_bars", {"symbols": symbols, "timeframe": timeframe, "days": days,
                                                "limit": limit, "feed": feed})

        @tool(name="get_news", description="Retrieves news articles for stocks.")
        async def get_news(symbols: str | None = None, limit: int = 10) -> str:
            return await out("get_news", {"symbols": symbols, "limit": limit})

        @tool(name="get_asset", description="Retrieves a single asset.")
        async def get_asset(symbol_or_asset_id: str) -> str:
            return await out("get_asset", {"symbol_or_asset_id": symbol_or_asset_id})

        @tool(name="get_clock", description="Retrieves current market status and next open/close times.")
        async def get_clock() -> str:
            return await out("get_clock", {})

        return [get_stock_latest_quote, get_stock_bars, get_news, get_asset, get_clock]

    def _order_tools(self) -> list[FunctionTool]:
        out = self._out

        @tool(name="place_stock_order", description="Place a stock or ETF order.", approval_mode="always_require")
        async def place_stock_order(symbol: str, side: str, qty: str | None = None, type: str = "market",
                                    time_in_force: str = "day", limit_price: str | None = None,
                                    client_order_id: Annotated[str | None, Field(
                                        description="Unique idempotency key.")] = None) -> str:
            return await out("place_stock_order", {"symbol": symbol, "side": side, "qty": qty, "type": type,
                                                   "time_in_force": time_in_force, "limit_price": limit_price,
                                                   "client_order_id": client_order_id})

        @tool(name="get_order_by_id", description="Retrieves a single order by its ID.")
        async def get_order_by_id(order_id: str) -> str:
            return await out("get_order_by_id", {"order_id": order_id})

        return [place_stock_order, get_order_by_id]
