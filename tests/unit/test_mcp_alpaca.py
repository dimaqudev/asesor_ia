"""market-mcp factory: paper only, allowlist, approval on orders, no secret leaks (SPEC-market-mcp MM-1..MM-4)."""
from __future__ import annotations

import pytest

from advisor.mcp_alpaca import ALPACA_ALLOWLIST, APPROVAL_MODE, AlpacaConfigError, make_alpaca_tool
from common.settings import MissingSetting, Settings

KEY, SECRET = "PKTESTKEY123", "secret-value-xyz"


def _settings(**over) -> Settings:
    base = {"alpaca_api_key": KEY, "alpaca_secret_key": SECRET}
    return Settings(_env_file=None, **{**base, **over})


def test_builds_restricted_tool_with_approval_on_orders():
    tool = make_alpaca_tool(_settings())
    assert tool.command == "uvx" and tool.args == ["alpaca-mcp-server"]
    assert list(tool.allowed_tools) == list(ALPACA_ALLOWLIST)
    assert tool.approval_mode == APPROVAL_MODE
    assert tool.approval_mode["always_require_approval"] == ["place_stock_order"]
    assert tool.approval_mode["default"] == "never_require"          # explicit default (no FutureWarning)
    assert tool.env["ALPACA_PAPER_TRADE"] == "true"
    assert tool.env["ALPACA_TOOLSETS"] == "account,trading,stock-data,news,assets"


def test_child_env_carries_only_alpaca_variables():
    tool = make_alpaca_tool(_settings(openai_api_key="sk-should-not-leak"))
    assert set(tool.env) == {"ALPACA_API_KEY", "ALPACA_SECRET_KEY", "ALPACA_PAPER_TRADE", "ALPACA_TOOLSETS"}
    assert "sk-should-not-leak" not in str(tool.env)


@pytest.mark.parametrize("dangerous", ["close_all_positions", "cancel_all_orders", "close_position",
                                       "place_crypto_order", "place_option_order"])
def test_dangerous_tools_are_not_allowed(dangerous):
    assert dangerous not in ALPACA_ALLOWLIST


@pytest.mark.parametrize("value", ["false", "False", "0", ""])
def test_refuses_live_trading(value):
    with pytest.raises(AlpacaConfigError) as e:
        make_alpaca_tool(_settings(alpaca_paper_trade=value))
    assert KEY not in str(e.value) and SECRET not in str(e.value)


def test_missing_key_is_a_clear_error_without_secret_values():
    with pytest.raises(MissingSetting, match="ALPACA_SECRET_KEY") as e:
        make_alpaca_tool(Settings(_env_file=None, alpaca_api_key=KEY))
    assert KEY not in str(e.value)
