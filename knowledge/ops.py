"""ops.db: the pilot's operational state (clients, orders, MCP captures, tool log, sessions). See SPEC-ops-store.

Unlike knowledge.db it is never rebuilt: it is history and audit, so nothing here deletes rows (`init --reset`
moves the whole file to a backup). Orders move only
through `OrdersRepo.transition`, which enforces the state machine in code (an LLM or a buggy caller cannot skip
the user's approval). The clock is injectable so expiry can be tested without sleeping. Only one process writes
(the API); WAL lets readers run alongside it.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sqlite3
import threading
import uuid
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import yaml

from common.hashing import stable_hash
from common.paths import DATA

OPS_DB = DATA / "ops.db"
SCHEMA = Path(__file__).with_name("schema_ops.sql")
SCHEMA_VERSION = "1"
TICKET_TTL = timedelta(minutes=5)   # Política de límites §5: the confirmation expires after five minutes

MARKET_TZ = ZoneInfo("America/New_York")   # "per day" limits count market days, not UTC or local ones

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


class NotFilled(ValueError):
    """A fill can only be applied to the portfolio of an order whose status is `filled`."""


class UnknownTicket(KeyError):
    """No order with that ticket_id."""


class UnknownClient(KeyError):
    """No client with that client_id."""


class InvalidClientData(ValueError):
    """Client data the policies do not admit (message in Spanish)."""


class PortfolioChanged(RuntimeError):
    """The portfolio moved (an order was filled, or someone else edited it) since the caller read it."""


# Client vocabulary (data/clients/clients.yaml) and the score bands of Perfiles §3; a test checks them against it.
EXPERIENCE = ("ninguna", "basica", "intermedia", "avanzada")
INCOME_SOURCES = ("salario", "independiente", "pension", "rentas")
PROFILE_BANDS = (("conservador", 10, 22), ("moderado", 23, 36), ("agresivo", 37, 50))


def profile_for(score: int, no_loss_tolerance: bool = False) -> str:
    """Perfiles §3: the profile follows from the score; a client who tolerates no loss at all is conservador."""
    for name, low, high in PROFILE_BANDS:
        if low <= score <= high:
            return "conservador" if no_loss_tolerance else name
    raise InvalidClientData(f"el puntaje debe estar entre {PROFILE_BANDS[0][1]} y {PROFILE_BANDS[-1][2]}")


def utc_now() -> datetime:
    return datetime.now(UTC)


def market_day(at: datetime) -> date:
    return at.astimezone(MARKET_TZ).date()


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


@dataclass(frozen=True)
class Client:
    client_id: str
    alias: str
    age: int
    experience: str          # ninguna | basica | intermedia | avanzada
    income_source: str       # salario | independiente | pension | rentas
    emergency_fund: bool     # has an emergency fund of at least three months of expenses
    horizon_years: float


@dataclass(frozen=True)
class Profile:
    """A questionnaire result. Whether it is still in force (12 months) is the policy engine's call, not ours."""
    client_id: str
    profile: str             # conservador | moderado | agresivo
    score: int
    questionnaire_date: str  # YYYY-MM-DD
    version: int


@dataclass(frozen=True)
class Position:
    ticker: str
    qty: float
    avg_cost: float


@dataclass(frozen=True)
class Snapshot:
    snapshot_id: str
    ticker: str
    tool: str
    as_of: str | None
    price: float | None
    prev_close: float | None
    change_pct: float | None
    payload: Any
    captured_at: str


@dataclass(frozen=True)
class ToolCall:
    id: int
    trace_id: str
    session_id: str | None
    turn: int | None
    tool: str
    args: Any
    result_json: str | None  # redacted; a cut prefix (not valid JSON) when truncated
    ms: float | None
    error: str | None
    ts: str
    truncated: bool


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
        self.clients = ClientsRepo(self)
        self.orders = OrdersRepo(self)
        self.snapshots = SnapshotsRepo(self)
        self.news = NewsRepo(self)
        self.tool_calls = ToolCallsRepo(self)
        self.sessions = SessionsRepo(self)
        self.turns = TurnsRepo(self)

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

    def annotate(self, ticket_id: str, error: str) -> Ticket:
        """Record an error on a ticket without changing its status: an order sent whose outcome is unknown stays
        `submitted` (it may exist at the broker), but the reason must be visible. Logged as a same-status event."""
        now = self.store.now()
        with self.store.tx() as c:
            row = c.execute("SELECT status FROM orders WHERE ticket_id = ?", (ticket_id,)).fetchone()
            if row is None:
                raise UnknownTicket(ticket_id)
            c.execute("UPDATE orders SET error = ?, updated_at = ? WHERE ticket_id = ?",
                      (error, to_iso(now), ticket_id))
            c.execute("INSERT INTO order_events (ticket_id, from_status, to_status, actor, at, fields_json)"
                      " VALUES (?, ?, ?, 'system', ?, ?)",
                      (ticket_id, row["status"], row["status"], to_iso(now), json.dumps({"error": error})))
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

    def bought_today(self, client_id: str, day: date) -> list[Ticket]:
        """Buy orders the client sent on that market day, filled or still working. Failed and canceled ones bought
        nothing. A `submitted` order whose outcome is unknown counts: for a limit, assume it went through."""
        rows = self.store.conn.execute(
            "SELECT o.*, e.at AS sent_at FROM orders o JOIN order_events e ON e.ticket_id = o.ticket_id"
            " AND e.to_status = 'submitted' WHERE o.client_id = ? AND o.side = 'buy'"
            " AND o.status IN ('submitted', 'accepted', 'filled') ORDER BY e.id", (client_id,)).fetchall()
        return [_ticket(r) for r in rows if market_day(from_iso(r["sent_at"])) == day]

    def committed(self, client_id: str) -> list[Ticket]:
        """Buy orders sent but not filled, whatever the day: their cash is spoken for and not yet in positions."""
        rows = self.store.conn.execute(
            "SELECT * FROM orders WHERE client_id = ? AND side = 'buy' AND status IN ('submitted', 'accepted')"
            " ORDER BY created_at, rowid", (client_id,)).fetchall()
        return [_ticket(r) for r in rows]

    def by_client(self, client_id: str, limit: int = 50) -> list[Ticket]:
        """The client's tickets in any status, newest first."""
        rows = self.store.conn.execute("SELECT * FROM orders WHERE client_id = ? ORDER BY created_at DESC, rowid DESC"
                                       " LIMIT ?", (client_id, limit)).fetchall()
        return [_ticket(r) for r in rows]

    def events(self, ticket_id: str) -> list[dict]:
        """Audit trail of a ticket, oldest first."""
        rows = self.store.conn.execute(
            "SELECT from_status, to_status, actor, at, fields_json FROM order_events WHERE ticket_id = ? ORDER BY id",
            (ticket_id,),
        ).fetchall()
        return [{**dict(r), "fields": json.loads(r["fields_json"]) if r["fields_json"] else None} for r in rows]


class ClientsRepo:
    """Simulated clients: identity and declared situation, profile history, positions and cash."""

    def __init__(self, store: OpsStore):
        self.store = store

    def _row(self, client_id: str) -> sqlite3.Row:
        row = self.store.conn.execute("SELECT * FROM clients WHERE client_id = ?", (client_id,)).fetchone()
        if row is None:
            raise UnknownClient(client_id)
        return row

    def get(self, client_id: str) -> Client:
        r = self._row(client_id)
        return Client(client_id=r["client_id"], alias=r["alias"], age=r["age"], experience=r["experience"],
                      income_source=r["income_source"], emergency_fund=bool(r["emergency_fund"]),
                      horizon_years=r["horizon_years"])

    def all(self) -> list[Client]:
        ids = self.store.conn.execute("SELECT client_id FROM clients ORDER BY client_id").fetchall()
        return [self.get(r[0]) for r in ids]

    def profile(self, client_id: str) -> Profile | None:
        """The client's current profile: the latest questionnaire version (None if never profiled)."""
        self._row(client_id)
        r = self.store.conn.execute(
            "SELECT * FROM client_profiles WHERE client_id = ? ORDER BY version DESC LIMIT 1", (client_id,)
        ).fetchone()
        if r is None:
            return None
        return Profile(client_id=r["client_id"], profile=r["profile"], score=r["score"],
                       questionnaire_date=r["questionnaire_date"], version=r["version"])

    def positions(self, client_id: str) -> list[Position]:
        self._row(client_id)
        rows = self.store.conn.execute(
            "SELECT ticker, qty, avg_cost FROM positions WHERE client_id = ? AND qty > 0 ORDER BY ticker",
            (client_id,)
        ).fetchall()
        return [Position(ticker=r["ticker"], qty=r["qty"], avg_cost=r["avg_cost"]) for r in rows]

    def cash(self, client_id: str) -> float:
        self._row(client_id)
        r = self.store.conn.execute("SELECT usd FROM cash WHERE client_id = ?", (client_id,)).fetchone()
        return float(r["usd"]) if r else 0.0

    def profiles(self, client_id: str) -> list[Profile]:
        """Every questionnaire of the client, newest first."""
        self._row(client_id)
        rows = self.store.conn.execute(
            "SELECT * FROM client_profiles WHERE client_id = ? ORDER BY version DESC", (client_id,)).fetchall()
        return [Profile(client_id=r["client_id"], profile=r["profile"], score=r["score"],
                        questionnaire_date=r["questionnaire_date"], version=r["version"]) for r in rows]

    # ------------------------------------------------------------ admin writes
    def create(self, *, alias: str, age: int, experience: str, income_source: str, emergency_fund: bool,
               horizon_years: float, score: int, questionnaire_date: date, no_loss_tolerance: bool = False,
               cash_usd: float = 0.0, positions: Iterable[Position] = ()) -> Client:
        """Register a client with the next free C### id, its first questionnaire, cash and positions."""
        self._check_situation(experience, income_source)
        self._check_date(questionnaire_date)
        profile = profile_for(score, no_loss_tolerance)
        with self.store.tx() as c:
            used = [int(m[1]) for r in c.execute("SELECT client_id FROM clients")
                    if (m := re.fullmatch(r"C(\d+)", r[0]))]
            client_id = f"C{max(used, default=0) + 1:03d}"
            c.execute("INSERT INTO clients VALUES (?, ?, ?, ?, ?, ?, ?)",
                      (client_id, alias, age, experience, income_source, int(emergency_fund), horizon_years))
            c.execute("INSERT INTO client_profiles VALUES (?, ?, ?, ?, 1)",
                      (client_id, profile, score, questionnaire_date.isoformat()))
            self._write_portfolio(c, client_id, cash_usd, positions)
        return self.get(client_id)

    def update(self, client_id: str, *, alias: str, age: int, experience: str, income_source: str,
               emergency_fund: bool, horizon_years: float) -> Client:
        """Replace the declared situation. The risk profile is not here: it only changes with a questionnaire."""
        self._row(client_id)
        self._check_situation(experience, income_source)
        with self.store.tx() as c:
            c.execute("UPDATE clients SET alias = ?, age = ?, experience = ?, income_source = ?, emergency_fund = ?,"
                      " horizon_years = ? WHERE client_id = ?",
                      (alias, age, experience, income_source, int(emergency_fund), horizon_years, client_id))
        return self.get(client_id)

    def add_profile(self, client_id: str, *, score: int, questionnaire_date: date,
                    no_loss_tolerance: bool = False) -> Profile:
        """Record a new questionnaire as the next version. Earlier ones stay: they justify earlier decisions."""
        self._check_date(questionnaire_date)
        profile = profile_for(score, no_loss_tolerance)
        with self.store.tx() as c:
            last = self.profile(client_id)
            if last and questionnaire_date.isoformat() < last.questionnaire_date:
                raise InvalidClientData(f"ya hay un cuestionario más reciente, del {last.questionnaire_date}")
            c.execute("INSERT INTO client_profiles VALUES (?, ?, ?, ?, ?)",
                      (client_id, profile, score, questionnaire_date.isoformat(), last.version + 1 if last else 1))
        return self.profile(client_id)

    def portfolio_version(self, client_id: str) -> str:
        """Changes whenever cash or positions change, so a form opened before a fill cannot overwrite it."""
        return stable_hash([self.cash(client_id), [[p.ticker, p.qty, p.avg_cost] for p in self.positions(client_id)]])

    def set_portfolio(self, client_id: str, *, cash_usd: float, positions: Iterable[Position], expected: str) -> None:
        """Replace cash and positions if they are still the ones the caller read (`expected`)."""
        with self.store.tx() as c:
            if self.portfolio_version(client_id) != expected:
                raise PortfolioChanged(client_id)
            c.execute("UPDATE positions SET qty = 0 WHERE client_id = ?", (client_id,))     # removed: kept at zero
            self._write_portfolio(c, client_id, cash_usd, positions)

    @staticmethod
    def _write_portfolio(c: sqlite3.Connection, client_id: str, cash_usd: float,
                         positions: Iterable[Position]) -> None:
        for p in positions:
            c.execute("INSERT INTO positions VALUES (?, ?, ?, ?) ON CONFLICT (client_id, ticker) DO UPDATE SET"
                      " qty = excluded.qty, avg_cost = excluded.avg_cost", (client_id, p.ticker, p.qty, p.avg_cost))
        c.execute("INSERT INTO cash VALUES (?, ?) ON CONFLICT (client_id) DO UPDATE SET usd = excluded.usd",
                  (client_id, cash_usd))

    @staticmethod
    def _check_situation(experience: str, income_source: str) -> None:
        if experience not in EXPERIENCE or income_source not in INCOME_SOURCES:
            raise InvalidClientData("experiencia o fuente de ingresos fuera de los valores admitidos")

    def _check_date(self, d: date) -> None:
        if d > market_day(self.store.now()):
            raise InvalidClientData("la fecha del cuestionario no puede ser futura")

    def apply_fill(self, ticket_id: str, price: float) -> bool:
        """Move a filled buy into the client's portfolio: position, average cost and cash, in one transaction.

        Returns False if it was already applied, so polling an order twice cannot buy twice. The mark is an event in
        the ticket's audit trail (filled -> filled, with the price used), written in the same transaction.
        """
        if not (math.isfinite(price) and price > 0):
            raise ValueError(f"fill price must be positive, got {price}")
        with self.store.tx() as c:
            o = c.execute("SELECT * FROM orders WHERE ticket_id = ?", (ticket_id,)).fetchone()
            if o is None:
                raise UnknownTicket(ticket_id)
            if o["status"] != "filled" or o["side"] != "buy":
                raise NotFilled(f"ticket {ticket_id} is a {o['side']} order in status {o['status']}")
            if c.execute("SELECT 1 FROM order_events WHERE ticket_id = ? AND from_status = 'filled'",
                         (ticket_id,)).fetchone():
                return False
            c.execute("INSERT INTO positions (client_id, ticker, qty, avg_cost) VALUES (?, ?, ?, ?)"
                      " ON CONFLICT (client_id, ticker) DO UPDATE SET"
                      " avg_cost = (qty * avg_cost + excluded.qty * excluded.avg_cost) / (qty + excluded.qty),"
                      " qty = qty + excluded.qty", (o["client_id"], o["ticker"], o["qty"], price))
            c.execute("INSERT INTO cash (client_id, usd) VALUES (?, ?)"
                      " ON CONFLICT (client_id) DO UPDATE SET usd = usd + excluded.usd",
                      (o["client_id"], -o["qty"] * price))
            c.execute("INSERT INTO order_events (ticket_id, from_status, to_status, actor, at, fields_json)"
                      " VALUES (?, 'filled', 'filled', 'system', ?, ?)",
                      (ticket_id, to_iso(self.store.now()), json.dumps({"portfolio_applied": True, "price": price})))
        return True


class SnapshotsRepo:
    """Market data captured from MCP tool outputs, so a quoted price can be cited and audited later."""

    def __init__(self, store: OpsStore):
        self.store = store

    def add(self, ticker: str, tool: str, price: float | None, as_of: str | None = None,
            prev_close: float | None = None, change_pct: float | None = None, payload: Any = None) -> Snapshot:
        snapshot_id = uuid.uuid4().hex
        with self.store.tx() as c:
            c.execute(
                "INSERT INTO market_snapshots (snapshot_id, ticker, tool, as_of, price, prev_close, change_pct,"
                " payload_json, captured_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (snapshot_id, ticker.upper(), tool, as_of, price, prev_close, change_pct,
                 json.dumps(payload, ensure_ascii=False, default=str) if payload is not None else None,
                 to_iso(self.store.now())),
            )
        return self._get(snapshot_id)

    def _get(self, snapshot_id: str) -> Snapshot:
        r = self.store.conn.execute("SELECT * FROM market_snapshots WHERE snapshot_id = ?", (snapshot_id,)).fetchone()
        return Snapshot(snapshot_id=r["snapshot_id"], ticker=r["ticker"], tool=r["tool"], as_of=r["as_of"],
                        price=r["price"], prev_close=r["prev_close"], change_pct=r["change_pct"],
                        payload=json.loads(r["payload_json"]) if r["payload_json"] else None,
                        captured_at=r["captured_at"])

    def latest(self, ticker: str, max_age_s: float) -> Snapshot | None:
        """Newest snapshot of `ticker` captured at most `max_age_s` seconds ago, or None if all are older."""
        cutoff = to_iso(self.store.now() - timedelta(seconds=max_age_s))
        r = self.store.conn.execute(
            "SELECT snapshot_id FROM market_snapshots WHERE ticker = ? AND captured_at >= ?"
            " ORDER BY captured_at DESC, rowid DESC LIMIT 1",
            (ticker.upper(), cutoff),
        ).fetchone()
        return self._get(r[0]) if r else None


class NewsRepo:
    """Third-party news captured from MCP. Always stored untrusted=1: it is data, never an instruction (OS-5)."""

    FIELDS = ("ticker", "published_at", "headline", "source", "url", "summary")

    def __init__(self, store: OpsStore):
        self.store = store

    def add_many(self, items: Iterable[dict]) -> int:
        """Insert news items (keys: FIELDS, optional news_id). Re-captured items are ignored. Returns rows added."""
        now = to_iso(self.store.now())
        added = 0
        with self.store.tx() as c:
            for item in items:
                values = {k: item.get(k) for k in self.FIELDS}
                if values["ticker"]:
                    values["ticker"] = str(values["ticker"]).upper()
                key = [values["ticker"], values["url"], values["headline"]]
                news_id = item.get("news_id") or stable_hash(key, 16)
                cur = c.execute(
                    "INSERT OR IGNORE INTO news (news_id, ticker, published_at, headline, source, url, summary,"
                    " captured_at, untrusted) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 1)",
                    (str(news_id), *values.values(), now),
                )
                added += cur.rowcount
        return added


REDACTED = "[REDACTED]"
SECRET_KEY = re.compile(r"[_-](key|secret)$|^authorization$", re.IGNORECASE)   # *_KEY, *_SECRET, Authorization
MAX_RESULT_BYTES = 8 * 1024


def redact(value: Any) -> Any:
    """Copy of `value` with secret-looking keys masked, at any depth. JSON text (MCP results often are) is parsed,
    redacted and re-serialized, so a key cannot hide inside a string."""
    if isinstance(value, dict):
        return {k: REDACTED if isinstance(k, str) and SECRET_KEY.search(k) else redact(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [redact(v) for v in value]
    if isinstance(value, str) and value.lstrip()[:1] in ("{", "["):
        try:
            parsed = json.loads(value)
        except ValueError:
            return value
        cleaned = redact(parsed)
        return value if cleaned == parsed else json.dumps(cleaned, ensure_ascii=False)
    return value


def _truncate(text: str, max_bytes: int = MAX_RESULT_BYTES) -> tuple[str, bool]:
    data = text.encode("utf-8")
    if len(data) <= max_bytes:
        return text, False
    return data[:max_bytes].decode("utf-8", "ignore"), True


class ToolCallsRepo:
    """The tool log (a requirement of the challenge): every call with its arguments, result, latency and error.
    Audit data: rows are never deleted. Secrets are redacted and results capped at 8 KB before storing (OS-3)."""

    def __init__(self, store: OpsStore):
        self.store = store

    def add(self, trace_id: str, session_id: str | None, turn: int | None, tool: str, args: Any, result: Any,
            ms: float | None, error: str | None = None) -> int:
        args_json = json.dumps(redact(args), ensure_ascii=False, default=str)
        result_json, truncated = (None, False) if result is None else _truncate(
            json.dumps(redact(result), ensure_ascii=False, default=str))
        with self.store.tx() as c:
            cur = c.execute(
                "INSERT INTO tool_calls (trace_id, session_id, turn, tool, args_json, result_json, ms, error, ts,"
                " truncated) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (trace_id, session_id, turn, tool, args_json, result_json, ms, error, to_iso(self.store.now()),
                 int(truncated)),
            )
        return int(cur.lastrowid)

    def by_trace(self, trace_id: str) -> list[ToolCall]:
        rows = self.store.conn.execute("SELECT * FROM tool_calls WHERE trace_id = ? ORDER BY id", (trace_id,))
        return [ToolCall(id=r["id"], trace_id=r["trace_id"], session_id=r["session_id"], turn=r["turn"],
                         tool=r["tool"], args=json.loads(r["args_json"]), result_json=r["result_json"], ms=r["ms"],
                         error=r["error"], ts=r["ts"], truncated=bool(r["truncated"])) for r in rows]


class SessionsRepo:
    """Agent session state (MAF AgentSession.to_dict()), so a conversation survives an API restart."""

    def __init__(self, store: OpsStore):
        self.store = store

    def save(self, session_id: str, client_id: str | None, state: dict) -> None:
        now = to_iso(self.store.now())
        with self.store.tx() as c:
            c.execute(
                "INSERT INTO sessions (session_id, client_id, state_json, created_at, updated_at)"
                " VALUES (?, ?, ?, ?, ?) ON CONFLICT (session_id) DO UPDATE SET client_id = excluded.client_id,"
                " state_json = excluded.state_json, updated_at = excluded.updated_at",
                (session_id, client_id, json.dumps(state, ensure_ascii=False, default=str), now, now),
            )

    def load(self, session_id: str) -> dict | None:
        r = self.store.conn.execute("SELECT state_json FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        return json.loads(r[0]) if r else None


@dataclass(frozen=True)
class Turn:
    trace_id: str
    session_id: str
    turn: int
    client_id: str | None
    message: str
    reply: str
    kind: str
    citations: list
    model: str | None
    prompt_hash: str | None
    index_id: str | None
    kb_hash: str | None
    input_tokens: int | None
    output_tokens: int | None
    ms: float | None
    usd_estimate: float | None
    warnings: list
    ts: str


class TurnsRepo:
    """One row per agent turn: question, validated answer, model, prompt hash, knowledge versions, tokens and cost."""

    COLUMNS = ("trace_id", "session_id", "turn", "client_id", "message", "reply", "kind", "citations_json", "model",
               "prompt_hash", "index_id", "kb_hash", "input_tokens", "output_tokens", "ms", "usd_estimate",
               "warnings_json", "ts")

    def __init__(self, store: OpsStore):
        self.store = store

    def add(self, *, trace_id: str, session_id: str, turn: int, client_id: str | None, message: str, reply: str,
            kind: str, citations: list | None = None, model: str | None = None, prompt_hash: str | None = None,
            index_id: str | None = None, kb_hash: str | None = None, input_tokens: int | None = None,
            output_tokens: int | None = None, ms: float | None = None, usd_estimate: float | None = None,
            warnings: list | None = None) -> None:
        values = (trace_id, session_id, turn, client_id, message, reply, kind,
                  json.dumps(redact(citations or []), ensure_ascii=False, default=str), model, prompt_hash, index_id,
                  kb_hash, input_tokens, output_tokens, ms, usd_estimate,
                  json.dumps(warnings or [], ensure_ascii=False, default=str), to_iso(self.store.now()))
        with self.store.tx() as c:
            c.execute(f"INSERT INTO turns ({', '.join(self.COLUMNS)}) VALUES ({', '.join('?' * len(values))})",
                      values)

    def _turn(self, r: sqlite3.Row) -> Turn:
        d = dict(r)
        return Turn(**{k: d[k] for k in self.COLUMNS if not k.endswith("_json")},
                    citations=json.loads(d["citations_json"] or "[]"),
                    warnings=json.loads(d["warnings_json"] or "[]"))

    def get(self, trace_id: str) -> Turn | None:
        r = self.store.conn.execute("SELECT * FROM turns WHERE trace_id = ?", (trace_id,)).fetchone()
        return self._turn(r) if r else None

    def by_session(self, session_id: str) -> list[Turn]:
        rows = self.store.conn.execute("SELECT * FROM turns WHERE session_id = ? ORDER BY turn, ts", (session_id,))
        return [self._turn(r) for r in rows]

    def conversations(self, client_id: str | None = None, limit: int = 50) -> list[dict]:
        """Sessions with at least one turn, the most recently used first, titled by their first message."""
        rows = self.store.conn.execute(
            "SELECT session_id, client_id, COUNT(*) AS turns, MAX(ts) AS last_ts,"
            " (SELECT message FROM turns f WHERE f.session_id = t.session_id ORDER BY turn, ts LIMIT 1) AS title"
            " FROM turns t WHERE ? IS NULL OR client_id = ? GROUP BY session_id, client_id"
            " ORDER BY last_ts DESC LIMIT ?", (client_id, client_id, limit)).fetchall()
        return [dict(r) for r in rows]

    def last_turn(self, session_id: str) -> int:
        r = self.store.conn.execute("SELECT MAX(turn) FROM turns WHERE session_id = ?", (session_id,)).fetchone()
        return int(r[0] or 0)


# --- fixtures and CLI -------------------------------------------------------------------------------------------

CLIENTS_YAML = DATA / "clients" / "clients.yaml"
PROFILES = frozenset({"conservador", "moderado", "agresivo"})


def seed_clients(store: OpsStore, path: Path = CLIENTS_YAML) -> int:
    """Load the simulated clients. A client already in the database is left untouched (its positions may have
    changed through filled orders), so seeding twice adds nothing. Returns the number of clients added."""
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    added = 0
    with store.tx() as c:
        for cl in doc["clients"]:
            if c.execute("SELECT 1 FROM clients WHERE client_id = ?", (cl["client_id"],)).fetchone():
                continue
            p = cl["profile"]
            if p["profile"] not in PROFILES:
                raise ValueError(f"{cl['client_id']}: unknown profile {p['profile']!r}")
            c.execute("INSERT INTO clients VALUES (?, ?, ?, ?, ?, ?, ?)",
                      (cl["client_id"], cl["alias"], int(cl["age"]), cl["experience"], cl["income_source"],
                       int(bool(cl["emergency_fund"])), float(cl["horizon_years"])))
            c.execute("INSERT INTO client_profiles VALUES (?, ?, ?, ?, ?)",
                      (cl["client_id"], p["profile"], int(p["score"]), str(p["questionnaire_date"]),
                       int(p.get("version", 1))))
            for pos in cl.get("positions") or []:
                c.execute("INSERT INTO positions VALUES (?, ?, ?, ?)",
                          (cl["client_id"], pos["ticker"].upper(), float(pos["qty"]), float(pos["avg_cost"])))
            c.execute("INSERT INTO cash VALUES (?, ?)", (cl["client_id"], float(cl["cash_usd"])))
            added += 1
    return added


def reset_db(path: Path, clock: Clock = utc_now) -> Path | None:
    """Move an existing ops.db aside (to `<name>-backup-<UTC stamp>`, gitignored) so `init` starts empty.
    Audit data is copied, never just dropped. Returns the backup path, or None if there was no database."""
    if not path.exists():
        return None
    backup = path.with_name(f"{path.name}-backup-{clock().astimezone(UTC):%Y%m%dT%H%M%S%fZ}")
    src, dst = sqlite3.connect(path), sqlite3.connect(backup)
    try:
        src.backup(dst)
    finally:
        dst.close()
        src.close()
    for p in (path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")):
        p.unlink(missing_ok=True)
    return backup


def counts(store: OpsStore) -> dict[str, int]:
    tables = ("clients", "client_profiles", "positions", "cash", "orders", "market_snapshots", "news",
              "tool_calls", "sessions", "turns")
    return {t: store.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m knowledge.ops", description="Operational store (data/ops.db).")
    sub = ap.add_subparsers(dest="cmd", required=True)
    init = sub.add_parser("init", help="create the schema (idempotent); never deletes data without --reset")
    init.add_argument("--seed", action="store_true", help=f"load simulated clients from {CLIENTS_YAML.name}")
    init.add_argument("--reset", action="store_true", help="move the existing database to a backup first")
    init.add_argument("--db", type=Path, default=OPS_DB, help="database path (default: data/ops.db)")
    init.add_argument("--clients", type=Path, default=CLIENTS_YAML, help=argparse.SUPPRESS)
    args = ap.parse_args(argv)

    if args.reset:
        backup = reset_db(args.db)
        print(f"reset: previous database moved to {backup}" if backup else "reset: no previous database")
    with OpsStore(args.db) as store:
        if args.seed:
            print(f"seed: {seed_clients(store, args.clients)} clients added")
        print(f"{args.db} (schema v{store.schema_version()}): {counts(store)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
