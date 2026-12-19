"""ops-store: what the order limits need to know (bought today, committed) and fills that reach the portfolio once."""
from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest

from knowledge.ops import NotFilled, OpsStore, UnknownTicket, seed_clients

T0 = datetime(2026, 12, 18, 15, 0, tzinfo=UTC)          # Friday, 10:00 in New York
FRIDAY = date(2026, 12, 18)


class FakeClock:
    now = T0

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock():
    return FakeClock()


@pytest.fixture
def store(tmp_path, clock):
    with OpsStore(tmp_path / "ops.db", clock=clock) as s:
        seed_clients(s)
        yield s


def _order(store, *path, client="C002", ticker="MSFT", qty=5, price=500.0) -> str:
    t = store.orders.create_ticket("s1", client, ticker, qty, est_price=price, est_amount=qty * price)
    for status in path:
        store.orders.transition(t.ticket_id, status, actor="user")
    return t.ticket_id


SENT = ("approved", "submitted")


def test_bought_today_counts_sent_and_filled_only(store):
    _order(store)
    _order(store, "rejected")
    _order(store, "approved")
    _order(store, *SENT, "failed")
    _order(store, *SENT, "accepted", "canceled")
    _order(store, *SENT, client="C003")
    expected = [_order(store, *SENT), _order(store, *SENT, "accepted"), _order(store, *SENT, "filled")]
    assert [t.ticket_id for t in store.orders.bought_today("C002", FRIDAY)] == expected


@pytest.mark.parametrize(("at", "day"), [
    (datetime(2026, 12, 19, 4, 59, tzinfo=UTC), FRIDAY),                 # 23:59 in New York, already Saturday in UTC
    (datetime(2026, 12, 19, 5, 0, tzinfo=UTC), date(2026, 12, 19)),
])
def test_the_day_is_the_market_day(store, clock, at, day):
    clock.now = at
    _order(store, *SENT)
    assert len(store.orders.bought_today("C002", day)) == 1
    assert store.orders.bought_today("C002", day + timedelta(days=1)) == []
    assert store.orders.bought_today("C002", day - timedelta(days=1)) == []


def test_committed_is_sent_but_not_filled_whatever_the_day(store, clock):
    old = _order(store, *SENT, "accepted")
    clock.now = T0 + timedelta(days=3)
    new = _order(store, *SENT)
    _order(store, *SENT, "filled")
    _order(store, "approved")
    assert [t.ticket_id for t in store.orders.committed("C002")] == [old, new]


def test_apply_fill_updates_the_portfolio_once(store):
    ticket = _order(store, *SENT, "filled")
    assert store.clients.apply_fill(ticket, 510.0) is True
    assert store.clients.apply_fill(ticket, 999.0) is False
    msft = {p.ticker: p for p in store.clients.positions("C002")}["MSFT"]
    assert (msft.qty, msft.avg_cost) == (5, 510.0)
    assert store.clients.cash("C002") == 10_000 - 5 * 510
    assert [e["to_status"] for e in store.orders.events(ticket)][-2:] == ["filled", "filled"]
    assert store.orders.events(ticket)[-1]["fields"] == {"portfolio_applied": True, "price": 510.0}


def test_apply_fill_averages_the_cost_of_an_existing_position(store):
    assert store.clients.apply_fill(_order(store, *SENT, "filled", ticker="IVV", qty=10, price=700), 700.0)
    ivv = {p.ticker: p for p in store.clients.positions("C002")}["IVV"]
    assert (ivv.qty, ivv.avg_cost) == (40, pytest.approx(625.0))         # (30 x 600 + 10 x 700) / 40


def test_apply_fill_needs_a_filled_order_and_a_real_price(store):
    ticket = _order(store, *SENT, "accepted")
    with pytest.raises(NotFilled):
        store.clients.apply_fill(ticket, 500.0)
    with pytest.raises(UnknownTicket):
        store.clients.apply_fill("nope", 500.0)
    store.orders.transition(ticket, "filled", actor="system")
    for bad in (0.0, -1.0, float("nan")):
        with pytest.raises(ValueError):
            store.clients.apply_fill(ticket, bad)
    assert store.clients.cash("C002") == 10_000
