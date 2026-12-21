"""Online check of the Alpaca MCP server through MAF (needs paper keys in .env; run with -m online)."""
from __future__ import annotations

import pytest

from advisor.mcp_alpaca import ALPACA_ALLOWLIST, make_alpaca_tool
from common.settings import get_settings

pytestmark = pytest.mark.online


def _skip_without_keys():
    s = get_settings()
    if not (s.alpaca_api_key and s.alpaca_secret_key):
        pytest.skip("ALPACA_API_KEY / ALPACA_SECRET_KEY not configured")


async def test_model_sees_exactly_the_allowlist():
    _skip_without_keys()
    async with make_alpaca_tool() as alpaca:
        assert {f.name for f in alpaca.functions} == set(ALPACA_ALLOWLIST)


async def test_clock_and_quote_respond():
    _skip_without_keys()
    async with make_alpaca_tool() as alpaca:
        clock = await alpaca.call_tool("get_clock")
        quote = await alpaca.call_tool("get_stock_latest_quote", symbols="AAPL")
    assert clock and quote
