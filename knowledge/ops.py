"""ops.db: the pilot's operational state (clients, orders, MCP captures, tool log, sessions). See SPEC-ops-store.

Unlike knowledge.db it is never rebuilt: it is history and audit, so nothing here deletes rows. Orders move only
through `OrdersRepo.transition`, which enforces the state machine in code (an LLM or a buggy caller cannot skip
the user's approval). The clock is injectable so expiry can be tested without sleeping. Only one process writes
(the API); WAL lets readers run alongside it.
"""
from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

from common.paths import DATA

OPS_DB = DATA / "ops.db"
SCHEMA = Path(__file__).with_name("schema_ops.sql")
SCHEMA_VERSION = "1"
TICKET_TTL = timedelta(minutes=5)   # Política de límites §5: the confirmation expires after five minutes

Clock = Callable[[], datetime]
Actor = Literal["user", "system", "agent"]
ACTORS: frozenset[str] = frozenset({"user", "system", "agent"})

# proposed -> approved -> submitted -> filled | accepted | failed ; proposed -> rejected | expired ;
# accepted -> filled | canceled (order sent while the market was closed). Anything else is InvalidTransition.
TRANSITIONS: dict[str, frozenset[str]] = {
    "proposed": frozenset({"approved", "rejected", "expired"}),
    "approved": frozenset({"submitted"}),
    "submitted": frozenset({"filled", "accepted", "failed"}),
    "accepted": frozenset({"filled", "canceled"}),
    "rejected": frozenset(),
    "expired": frozenset(),
    "filled": frozenset(),
    "failed": frozenset(),
    "canceled": frozenset(),
}
STATUSES: frozenset[str] = frozenset(TRANSITIONS)
TRANSITION_FIELDS = frozenset({"alpaca_order_id", "error"})   # extra columns a transition may set


class InvalidTransition(ValueError):
    """The requested status change is not an edge of the order state machine (or its guard failed)."""


class UnknownTicket(KeyError):
    """No order with that ticket_id."""


def utc_now() -> datetime:
    return datetime.now(UTC)


def to_iso(dt: datetime) -> str:
    """ISO-8601 UTC with fixed width, so stored timestamps also compare correctly as text."""
    if dt.tzinfo is None:
        raise ValueError("naive datetime: the clock must return timezone-aware datetimes")
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def from_iso(s: str) -> datetime:
    return datetime.fromisoformat(s)


@dataclass(frozen=True)
class Ticket:
    ticket_id: str
    session_id: str
    client_id: str
    ticker: str
    qty: float
    side: str
    type: str
    est_price: float | None
    est_amount: float | None
    checks: dict | None
    status: str
    alpaca_order_id: str | None
    created_at: str
    decided_at: str | None
    expires_at: str
    actor: str | None
    error: str | None

    def is_expired(self, now: datetime) -> bool:
        return now > from_iso(self.expires_at)


def _ticket(row: sqlite3.Row) -> Ticket:
    return Ticket(
        ticket_id=row["ticket_id"], session_id=row["session_id"], client_id=row["client_id"], ticker=row["ticker"],
        qty=row["qty"], side=row["side"], type=row["type"], est_price=row["est_price"], est_amount=row["est_amount"],
        checks=json.loads(row["checks_json"]) if row["checks_json"] else None, status=row["status"],
        alpaca_order_id=row["alpaca_order_id"], created_at=row["created_at"], decided_at=row["decided_at"],
        expires_at=row["expires_at"], actor=row["actor"], error=row["error"],
    )


class OpsStore:
    """One SQLite connection to ops.db plus the repositories that use it. Creates the schema if missing."""

    def __init__(self, path: Path = OPS_DB, clock: Clock = utc_now):
        self.path = Path(path)
        self.clock = clock
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # isolation_level=None: autocommit, transactions are explicit (BEGIN IMMEDIATE in `tx`).
        # check_same_thread=False + a lock: the API may call from its thread pool; writes are serialized here.
        self.conn = sqlite3.connect(self.path, isolation_level=None, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=5000")
        self._apply_schema()
        self.orders = OrdersRepo(self)

    def _apply_schema(self) -> None:
        # executescript commits on its own, so it runs outside `tx`; every statement is IF NOT EXISTS.
        with self._lock:
            self.conn.executescript(SCHEMA.read_text(encoding="utf-8"))
            self.conn.execute("INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
                              (SCHEMA_VERSION,))

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        """A write transaction: BEGIN IMMEDIATE takes the write lock up front, so check-then-update is atomic."""
        with self._lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield self.conn
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            self.conn.execute("COMMIT")

    def now(self) -> datetime:
        return self.clock()

    def schema_version(self) -> str:
        return self.conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()[0]

    def close(self) -> None:
        self.conn.close()

    def __enter__(self) -> OpsStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class OrdersRepo:
    """Order tickets and their state machine. `transition` is the only way to change a ticket's status."""

    def __init__(self, store: OpsStore):
        self.store = store

    def create_ticket(self, session_id: str, client_id: str, symbol: str, qty: float, side: str = "buy",
                      type: str = "market", est_price: float | None = None, est_amount: float | None = None,
                      checks: dict | None = None) -> Ticket:
        """Record a proposed order awaiting the user's confirmation; it expires TICKET_TTL after creation."""
        if qty <= 0:
            raise ValueError("qty must be positive")
        now = self.store.now()
        ticket_id = uuid.uuid4().hex
        with self.store.tx() as c:
            c.execute(
                "INSERT INTO orders (ticket_id, session_id, client_id, ticker, qty, side, type, est_price,"
                " est_amount, checks_json, status, created_at, expires_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'proposed', ?, ?, ?)",
                (ticket_id, session_id, client_id, symbol.upper(), float(qty), side, type, est_price, est_amount,
                 json.dumps(checks, ensure_ascii=False) if checks is not None else None,
                 to_iso(now), to_iso(now + TICKET_TTL), to_iso(now)),
            )
            c.execute("INSERT INTO order_events (ticket_id, from_status, to_status, actor, at)"
                      " VALUES (?, ?, ?, ?, ?)", (ticket_id, None, "proposed", "agent", to_iso(now)))
        return self.get(ticket_id)

    def get(self, ticket_id: str) -> Ticket:
        row = self.store.conn.execute("SELECT * FROM orders WHERE ticket_id = ?", (ticket_id,)).fetchone()
        if row is None:
            raise UnknownTicket(ticket_id)
        return _ticket(row)

    def transition(self, ticket_id: str, to: str, *, actor: Actor, **fields: Any) -> Ticket:
        """Move a ticket along the state machine, recording when (decided_at) and who (actor).

        Guards on top of the graph: a proposed ticket can be approved only before it expires, and marked expired
        only after. `fields` may set alpaca_order_id and error.
        """
        if to not in STATUSES:
            raise InvalidTransition(f"unknown status {to!r}")
        if actor not in ACTORS:
            raise ValueError(f"actor must be one of {sorted(ACTORS)}, got {actor!r}")
        unknown = set(fields) - TRANSITION_FIELDS
        if unknown:
            raise ValueError(f"transition cannot set {sorted(unknown)}; allowed: {sorted(TRANSITION_FIELDS)}")
        now = self.store.now()
        with self.store.tx() as c:
            row = c.execute("SELECT * FROM orders WHERE ticket_id = ?", (ticket_id,)).fetchone()
            if row is None:
                raise UnknownTicket(ticket_id)
            current = row["status"]
            if to not in TRANSITIONS[current]:
                raise InvalidTransition(f"{current} -> {to} is not allowed for ticket {ticket_id}")
            expired = now > from_iso(row["expires_at"])
            if current == "proposed" and to == "approved" and expired:
                raise InvalidTransition(f"ticket {ticket_id} expired at {row['expires_at']}; propose it again")
            if current == "proposed" and to == "expired" and not expired:
                raise InvalidTransition(f"ticket {ticket_id} does not expire until {row['expires_at']}")
            sets = {"status": to, "decided_at": to_iso(now), "actor": actor, "updated_at": to_iso(now), **fields}
            assignments = ", ".join(f"{k} = ?" for k in sets)
            c.execute(f"UPDATE orders SET {assignments} WHERE ticket_id = ? AND status = ?",
                      (*sets.values(), ticket_id, current))
            c.execute("INSERT INTO order_events (ticket_id, from_status, to_status, actor, at, fields_json)"
                      " VALUES (?, ?, ?, ?, ?, ?)",
                      (ticket_id, current, to, actor, to_iso(now),
                       json.dumps(fields, ensure_ascii=False, default=str) if fields else None))
        return self.get(ticket_id)

    def valid_ticket(self, session_id: str, symbol: str, qty: float, now: datetime | None = None) -> Ticket | None:
        """The newest ticket the user can still confirm: proposed, unexpired, same session, symbol and quantity."""
        now = now or self.store.now()
        rows = self.store.conn.execute(
            "SELECT * FROM orders WHERE session_id = ? AND ticker = ? AND status = 'proposed'"
            " ORDER BY created_at DESC, rowid DESC",
            (session_id, symbol.upper()),
        ).fetchall()
        for row in rows:
            ticket = _ticket(row)
            if abs(ticket.qty - float(qty)) < 1e-9 and not ticket.is_expired(now):
                return ticket
        return None

    def events(self, ticket_id: str) -> list[dict]:
        """Audit trail of a ticket, oldest first."""
        rows = self.store.conn.execute(
            "SELECT from_status, to_status, actor, at, fields_json FROM order_events WHERE ticket_id = ? ORDER BY id",
            (ticket_id,),
        ).fetchall()
        return [{**dict(r), "fields": json.loads(r["fields_json"]) if r["fields_json"] else None} for r in rows]
