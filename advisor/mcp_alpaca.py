"""Alpaca market data, account and paper orders for the advisor, through MAF's MCP tools (spec: SPEC-market-mcp).

Three guarantees, each enforced here and tested:
  1. Paper trading only: the factory refuses to build unless ALPACA_PAPER_TRADE is "true".
  2. Least privilege, in layers: the server only loads the toolsets we name (ALPACA_TOOLSETS) and MAF only exposes
     the tools in ALPACA_ALLOWLIST to the model. (Argument checks on orders are a third layer: OrderGuard.)
  3. place_stock_order always needs explicit human approval (MAF approval flow); every other tool never does.
The child process gets only the Alpaca variables on top of the MCP SDK's safe default environment, so other
secrets (e.g. the OpenAI key) never reach the third-party server.
"""
from __future__ import annotations

from agent_framework import MCPStdioTool

from common.settings import Settings, get_settings

ALPACA_ALLOWLIST: tuple[str, ...] = (
    "get_account_info", "get_all_positions", "get_stock_latest_quote", "get_stock_bars",
    "get_news", "get_asset", "get_clock", "place_stock_order", "get_order_by_id",
)
# `default` is explicit on purpose: without it, tools not listed here would not require approval.
APPROVAL_MODE = {"always_require_approval": ["place_stock_order"], "default": "never_require"}
REQUEST_TIMEOUT_S = 20


class AlpacaConfigError(RuntimeError):
    """The Alpaca MCP tool cannot be built safely with the current settings."""


def alpaca_env(settings: Settings) -> dict[str, str]:
    if settings.alpaca_paper_trade.strip().lower() != "true":
        raise AlpacaConfigError("ALPACA_PAPER_TRADE must be 'true': this pilot only trades on paper")
    return {
        "ALPACA_API_KEY": settings.require("alpaca_api_key"),
        "ALPACA_SECRET_KEY": settings.require("alpaca_secret_key"),
        "ALPACA_PAPER_TRADE": "true",
        "ALPACA_TOOLSETS": settings.alpaca_toolsets,
    }


def make_alpaca_tool(settings: Settings | None = None) -> MCPStdioTool:
    """Build (not connect) the Alpaca MCP tool. Use it as `async with make_alpaca_tool() as alpaca: ...`."""
    settings = settings or get_settings()
    return MCPStdioTool(
        name="alpaca",
        description="Alpaca (paper trading): market data, news, account, positions and buy orders",
        command="uvx",
        args=["alpaca-mcp-server"],
        env=alpaca_env(settings),
        allowed_tools=list(ALPACA_ALLOWLIST),
        approval_mode=APPROVAL_MODE,
        request_timeout=REQUEST_TIMEOUT_S,
    )
