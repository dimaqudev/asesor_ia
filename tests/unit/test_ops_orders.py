"""Order state machine: every edge of the graph passes, every other pair raises, expiry follows a fake clock."""
from __future__ import annotations

import itertools
from datetime import UTC, datetime, timedelta

import pytest

from knowledge.ops import (
    STATUSES,
    TRANSITIONS,
    InvalidTransition,
    OpsStore,
    UnknownTicket,
    from_iso,
    to_iso,
)

T0 = datetime(2026, 12, 18, 15, 0, 0, tzinfo=UTC)

VALID_EDGES = {
    ("proposed", "approved"), ("proposed", "rejected"), ("proposed", "expired"),
    ("approved", "submitted"),
    ("submitted", "filled"), ("submitted", "accepted"), ("submitted", "failed"),
    ("accepted", "filled"), ("accepted", "canceled"),
}
# Shortest valid path from a fresh ticket to each status (expired needs the clock moved past the TTL).
PATH_TO = {
    "proposed": [],
    "approved": ["approved"],
    "rejected": ["rejected"],
    "expired": ["expired"],
    "submitted": ["approved", "submitted"],
    "filled": ["approved", "submitted", "filled"],
    "failed": ["approved", "submitted", "failed"],
    "accepted": ["approved", "submitted", "accepted"],
    "canceled": ["approved", "submitted", "accepted", "canceled"],
}


class FakeClock:
    def __init__(self, now: datetime = T0):
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: float) -> None:
        self.now += timedelta(**kw)


@pytest.fixture
def clock() -> FakeClock:
    return FakeClock()


@pytest.fixture
def store(tmp_path, clock):
    s = OpsStore(tmp_path / "ops.db", clock=clock)
    yield s
    s.close()


def _new(store: OpsStore, session="S1", symbol="msft", qty=5.0):
    return store.orders.create_ticket(session, "C002", symbol, qty, est_price=480.0, est_amount=2400.0,
                                      checks={"suitability": "ok"})


def _walk(store: OpsStore, clock: FakeClock, status: str):
    t = _new(store)
    for step in PATH_TO[status]:
        if step == "expired":
            clock.advance(minutes=5, seconds=1)
        t = store.orders.transition(t.ticket_id, step, actor="system")
    assert t.status == status
    return t


def test_graph_constant_matches_spec():
    assert {(a, b) for a, nxt in TRANSITIONS.items() for b in nxt} == VALID_EDGES
    assert STATUSES == set(PATH_TO)


@pytest.mark.parametrize(("src", "dst"), sorted(itertools.product(sorted(STATUSES), repeat=2)))
def test_exhaustive_transition_table(store, clock, src, dst):
    t = _walk(store, clock, src)
    if dst == "expired" and src == "proposed":
        clock.advance(minutes=5, seconds=1)
    if (src, dst) in VALID_EDGES:
        out = store.orders.transition(t.ticket_id, dst, actor="user")
        assert out.status == dst
        assert out.actor == "user" and out.decided_at == to_iso(clock.now)
    else:
        with pytest.raises(InvalidTransition):
            store.orders.transition(t.ticket_id, dst, actor="user")
        assert store.orders.get(t.ticket_id).status == src       # a failed transition changes nothing


def test_create_ticket_fields(store):
    t = _new(store)
    assert t.status == "proposed" and t.ticker == "MSFT" and t.qty == 5.0 and t.side == "buy"
    assert t.type == "market" and t.checks == {"suitability": "ok"} and t.est_amount == 2400.0
    assert t.created_at == "2026-12-18T15:00:00.000000Z"
    assert from_iso(t.expires_at) - from_iso(t.created_at) == timedelta(minutes=5)
    assert t.decided_at is None and t.actor is None and t.alpaca_order_id is None


def test_create_ticket_rejects_non_positive_qty(store):
    with pytest.raises(ValueError):
        store.orders.create_ticket("S1", "C002", "MSFT", 0)


def test_transition_sets_fields_and_records_events(store):
    t = _new(store)
    store.orders.transition(t.ticket_id, "approved", actor="user")
    store.orders.transition(t.ticket_id, "submitted", actor="system", alpaca_order_id="alp-123")
    out = store.orders.transition(t.ticket_id, "failed", actor="system", error="insufficient buying power")
    assert out.alpaca_order_id == "alp-123" and out.error == "insufficient buying power"
    events = store.orders.events(t.ticket_id)
    assert [(e["from_status"], e["to_status"], e["actor"]) for e in events] == [
        (None, "proposed", "agent"), ("proposed", "approved", "user"),
        ("approved", "submitted", "system"), ("submitted", "failed", "system")]
    assert events[2]["fields"] == {"alpaca_order_id": "alp-123"} and events[1]["fields"] is None


def test_transition_rejects_bad_input(store):
    t = _new(store)
    with pytest.raises(InvalidTransition, match="unknown status"):
        store.orders.transition(t.ticket_id, "done", actor="user")
    with pytest.raises(ValueError, match="actor"):
        store.orders.transition(t.ticket_id, "approved", actor="llm")  # type: ignore[arg-type]
    with pytest.raises(ValueError, match="cannot set"):
        store.orders.transition(t.ticket_id, "approved", actor="user", status="filled")
    with pytest.raises(UnknownTicket):
        store.orders.transition("nope", "approved", actor="user")
    with pytest.raises(UnknownTicket):
        store.orders.get("nope")
    assert store.orders.get(t.ticket_id).status == "proposed"


def test_expiry_with_fake_clock(store, clock):
    t = _new(store)
    clock.advance(minutes=4, seconds=59)
    assert store.orders.valid_ticket("S1", "MSFT", 5).ticket_id == t.ticket_id
    with pytest.raises(InvalidTransition, match="does not expire"):
        store.orders.transition(t.ticket_id, "expired", actor="system")
    clock.advance(seconds=2)                                     # 5:01
    assert store.orders.valid_ticket("S1", "MSFT", 5) is None
    assert store.orders.get(t.ticket_id).is_expired(clock.now)
    out = store.orders.transition(t.ticket_id, "expired", actor="system")
    assert out.status == "expired" and out.actor == "system"


def test_expired_ticket_cannot_be_approved(store, clock):
    t = _new(store)
    clock.advance(minutes=5, seconds=1)
    with pytest.raises(InvalidTransition, match="expired"):
        store.orders.transition(t.ticket_id, "approved", actor="user")
    assert store.orders.get(t.ticket_id).status == "proposed"


def test_ticket_at_exactly_five_minutes_is_still_valid(store, clock):
    _new(store)
    clock.advance(minutes=5)
    assert store.orders.valid_ticket("S1", "MSFT", 5) is not None


def test_valid_ticket_explicit_now(store):
    _new(store)
    assert store.orders.valid_ticket("S1", "MSFT", 5, now=T0 + timedelta(minutes=4, seconds=59)) is not None
    assert store.orders.valid_ticket("S1", "MSFT", 5, now=T0 + timedelta(minutes=5, seconds=1)) is None


def test_valid_ticket_matches_session_symbol_and_qty(store):
    t = _new(store)
    assert store.orders.valid_ticket("S1", "msft", 5.0).ticket_id == t.ticket_id   # symbol case-insensitive
    assert store.orders.valid_ticket("S2", "MSFT", 5) is None                       # other session
    assert store.orders.valid_ticket("S1", "AAPL", 5) is None                       # other symbol
    assert store.orders.valid_ticket("S1", "MSFT", 6) is None                       # other quantity
    assert store.orders.valid_ticket("S1", "MSFT", 4.999) is None


@pytest.mark.parametrize("status", ["approved", "rejected", "submitted", "filled"])
def test_valid_ticket_ignores_non_proposed(store, clock, status):
    _walk(store, clock, status)
    assert store.orders.valid_ticket("S1", "MSFT", 5) is None


def test_valid_ticket_returns_newest_unexpired(store, clock):
    old = _new(store)
    clock.advance(minutes=3)
    new = _new(store)
    assert store.orders.valid_ticket("S1", "MSFT", 5).ticket_id == new.ticket_id
    clock.advance(minutes=2, seconds=30)                         # old expired, new still valid
    assert store.orders.valid_ticket("S1", "MSFT", 5).ticket_id == new.ticket_id
    store.orders.transition(new.ticket_id, "rejected", actor="user")
    assert store.orders.valid_ticket("S1", "MSFT", 5) is None
    assert store.orders.get(old.ticket_id).status == "proposed"


def test_store_creates_schema_with_wal_and_version(tmp_path, clock):
    path = tmp_path / "nested" / "ops.db"
    with OpsStore(path, clock=clock) as s:
        assert s.conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert s.schema_version() == "1"
        t = _new(s)
    with OpsStore(path, clock=clock) as s:                       # reopening keeps data, schema is idempotent
        assert s.orders.get(t.ticket_id).status == "proposed"


def test_naive_clock_is_rejected(tmp_path):
    with OpsStore(tmp_path / "ops.db", clock=lambda: datetime(2026, 12, 18)) as s:
        with pytest.raises(ValueError, match="naive"):
            _new(s)


def test_tx_rolls_back_on_error(store):
    with pytest.raises(RuntimeError):
        with store.tx() as c:
            c.execute("INSERT INTO meta (key, value) VALUES ('x', 'y')")
            raise RuntimeError("boom")
    assert store.conn.execute("SELECT COUNT(*) FROM meta WHERE key = 'x'").fetchone()[0] == 0
