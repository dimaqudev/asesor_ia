import json

import pytest

from advisor.market import MarketError, MarketGateway, MarketUnavailable, payload
from advisor.sim.fake_alpaca import FakeAlpaca
from tests.agent_support import T0, FakeClock


def gw(alpaca, clock=None, log=None):
    return MarketGateway(alpaca.call, clock=clock or FakeClock(),
                         on_call=(lambda *a: log.append(a)) if log is not None else None)


async def test_quote_uses_the_ask_when_the_market_is_open():
    q = await gw(FakeAlpaca(today=T0.date())).quote("msft")
    assert (q.ticker, q.source) == ("MSFT", "ask") and q.price == pytest.approx(500.25)


async def test_quote_falls_back_to_the_last_close_with_its_date():
    a = FakeAlpaca(market_open=False, today=T0.date())
    q = await gw(a).quote("MSFT")
    assert q.source == "last_close" and q.price == 500.0 and q.as_of == "2026-12-17"


async def test_bars_account_and_order_are_parsed():
    a = FakeAlpaca(today=T0.date())
    g = gw(a)
    bars = await g.bars("NVDA")
    assert len(bars) > 250 and bars[-1].close == 180.0 and bars[0].date < bars[-1].date
    acct = await g.account()
    assert acct.buying_power == 100_000.0
    order = a._place_stock_order("MSFT", "buy", qty="2")
    view = await g.order(order["id"])
    assert view.status == "filled" and view.qty == 2 and view.filled_avg_price == pytest.approx(500.25)


def test_payload_unwraps_the_envelope_and_raises_api_errors():
    env = {"_alpaca_mcp_security": {"trust": "untrusted_tool_output"}, "data": {"a": 1}}
    assert payload(json.dumps(env)) == {"a": 1}
    with pytest.raises(MarketError) as e:
        payload({"_alpaca_mcp_security": {}, "data": {"error": {"message": "x", "timeout": True}}})
    assert e.value.timeout
    with pytest.raises(MarketError):
        payload("not json")


async def test_every_call_is_reported_for_the_log():
    log = []
    await gw(FakeAlpaca(today=T0.date()), log=log).quote("AAPL")
    assert log[0][0] == "gateway.get_stock_latest_quote" and log[0][4] is None


async def test_breaker_opens_after_three_failures_and_closes_after_cooldown():
    a, clock = FakeAlpaca(down=True, today=T0.date()), FakeClock()
    g = gw(a, clock)
    for _ in range(3):
        with pytest.raises(MarketUnavailable):
            await g.quote("AAPL")
    assert not g.available
    with pytest.raises(MarketUnavailable):
        await g.quote("AAPL")
    assert len(a.calls) == 3                           # the open breaker does not call Alpaca
    clock.advance(seconds=61)
    a.down = False
    assert g.available and (await g.quote("AAPL")).source == "ask"


async def test_api_errors_do_not_open_the_breaker():
    g = gw(FakeAlpaca(today=T0.date()))
    for _ in range(4):
        with pytest.raises(MarketError):
            await g.quote("ZZZZ")
    assert g.available


async def test_no_caller_means_unavailable():
    with pytest.raises(MarketUnavailable):
        await MarketGateway(None).quote("AAPL")
