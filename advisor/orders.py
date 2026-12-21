"""Order flow: what turns an LLM's wish into an order at the broker, and every check on the way.

  preparar_orden -> policy-engine -> ticket `proposed` (5 min)
  place_stock_order -> MAF pauses -> precheck (here) -> the user sees the approval, or it is rejected automatically
  user approves -> expiry + suitability rechecked with current prices and orders -> `approved`
  -> OrderGuard (middleware) compares the arguments again -> `submitted` -> Alpaca -> filled | accepted | failed

The ticket is checked twice because MAF asks for the approval *before* any middleware runs. Suitability is rechecked
at approval because two tickets that each fit can exceed a limit together. Orders are never retried.
"""
from __future__ import annotations

from dataclasses import dataclass

from advisor.market import MarketError, MarketGateway, MarketUnavailable, Quote
from advisor.policy import Commitment, Holding, PolicyInput, PolicyRules, SuitabilityResult, evaluate
from advisor.tools.trend import beta as compute_beta
from common import tracing
from ops.store import OpsStore, Ticket, market_day

ORDER_TYPES = ("market", "limit")
# Arguments place_stock_order may carry. Anything else set (notional, stops, brackets, extended hours, routing...)
# means an order the policy engine never saw, so it is refused.
ALLOWED_ARGS = {"symbol", "side", "qty", "type", "time_in_force", "limit_price", "client_order_id"}
BENCHMARK = "IVV"
# Alpaca order statuses: still working, and over without buying anything.
WORKING = {"new", "accepted", "pending_new", "partially_filled", "accepted_for_bidding", "held"}
DEAD = {"rejected", "canceled", "expired", "suspended", "stopped"}


class OrderBlocked(ValueError):
    """The requested order does not match a ticket the user can confirm (message in Spanish)."""


def _qty(v) -> float | None:
    try:
        return float(v)
    except (TypeError, ValueError):
        return None


def _pilot_limits(ticket: Ticket, args: dict) -> str | None:
    extra = sorted(k for k, v in args.items() if k not in ALLOWED_ARGS and v not in (None, False, "", "simple"))
    if extra:
        return f"argumentos no permitidos en el piloto: {', '.join(extra)}"
    if str(args.get("side", "")).lower() != "buy":
        return "en el piloto solo se permiten compras (Límites §4)"
    if str(args.get("time_in_force", "day")).lower() != "day":
        return "time_in_force debe ser 'day'"
    return None


def _what_and_how_many(ticket: Ticket, args: dict) -> str | None:
    if str(args.get("symbol", "")).upper() != ticket.ticker:
        return f"el símbolo no coincide con el ticket ({ticket.ticker})"
    q = _qty(args.get("qty"))
    if q is None or abs(q - ticket.qty) > 1e-9:
        return f"la cantidad no coincide con el ticket ({ticket.qty:g})"
    return None


def _order_type(ticket: Ticket, args: dict) -> str | None:
    typ = str(args.get("type", "market")).lower()
    if typ != ticket.type:
        return f"el tipo de orden no coincide con el ticket ({ticket.type})"
    if typ == "limit":
        lp = _qty(args.get("limit_price"))
        if lp is None or ticket.est_price is None or abs(lp - ticket.est_price) > 1e-6:
            return f"el precio límite no coincide con el ticket ({ticket.est_price})"
    elif args.get("limit_price") not in (None, ""):
        return "una orden a mercado no lleva precio límite"
    return None


def _ticket_id(ticket: Ticket, args: dict) -> str | None:
    if args.get("client_order_id") != ticket.ticket_id:
        return f"client_order_id debe ser el ticket_id ({ticket.ticket_id})"
    return None


def mismatch(ticket: Ticket, args: dict) -> str | None:
    """Why `args` (place_stock_order) are not exactly the order of `ticket`, or None if they are. The first failing
    check, in this order, is the reason."""
    for check in (_pilot_limits, _what_and_how_many, _order_type, _ticket_id):
        reason = check(ticket, args)
        if reason:
            return reason
    return None


def precheck(store: OpsStore, session_id: str, args: dict) -> Ticket:
    """Before the user sees an approval: a proposed, unexpired ticket of this session with identical arguments."""
    cid = args.get("client_order_id")
    if not cid:
        raise OrderBlocked("falta client_order_id: usa el ticket_id que devolvió preparar_orden")
    try:
        ticket = store.orders.get(str(cid))
    except KeyError:
        raise OrderBlocked("no existe un ticket con ese client_order_id; llama primero a preparar_orden") from None
    if ticket.session_id != session_id:
        raise OrderBlocked("el ticket no pertenece a esta sesión")
    if ticket.status != "proposed":
        raise OrderBlocked(f"el ticket está en estado {ticket.status}; prepara la orden de nuevo")
    if ticket.is_expired(store.now()):
        raise OrderBlocked("el ticket venció (5 minutos); prepara la orden de nuevo")
    reason = mismatch(ticket, args)
    if reason:
        raise OrderBlocked(reason)
    return ticket


def guard(store: OpsStore, session_id: str, args: dict) -> Ticket:
    """At execution: the ticket must be `approved` in this session, with identical arguments. Blocks a second run of
    the same ticket, since it leaves `approved` as soon as it is submitted."""
    cid = args.get("client_order_id")
    try:
        ticket = store.orders.get(str(cid)) if cid else None
    except KeyError:
        ticket = None
    if ticket is None or ticket.session_id != session_id:
        raise OrderBlocked("no hay un ticket aprobado para esta orden")
    if ticket.status != "approved":
        raise OrderBlocked(f"el ticket no está aprobado (estado {ticket.status})")
    reason = mismatch(ticket, args)
    if reason:
        raise OrderBlocked(reason)
    return ticket


def evaluate_traced(x: PolicyInput, rules: PolicyRules) -> SuitabilityResult:
    """The policy engine, as a `policy.evaluate` span: inputs, verdict, failing rules and the maximum."""
    with tracing.span("policy.evaluate", "chain", ticker=x.asset.ticker, purpose=x.purpose, qty=x.qty) as sp:
        sp.inputs({"client_id": x.client.client_id, "profile": x.profile.profile if x.profile else None,
                   "ticker": x.asset.ticker, "qty": x.qty, "price_usd": x.price_usd, "beta": x.beta,
                   "cash_usd": x.cash_usd, "buying_power_usd": x.buying_power_usd, "purpose": x.purpose,
                   "holdings": [(h.asset.ticker, h.qty, h.price, h.price_source) for h in x.holdings],
                   "committed": [(c.asset.ticker, c.amount_usd) for c in x.committed],
                   "bought_today": [(c.asset.ticker, c.amount_usd) for c in x.bought_today]})
        r = evaluate(x, rules)
        failed = [c.rule_id for c in r.checks if c.status in ("fail", "not_evaluated", "review")]
        sp.set(verdict=r.verdict, failed_rules=",".join(failed) or None, max_qty=r.max_qty,
               binding_rule=r.binding_rule, rules_version=r.rules_version)
        sp.outputs(r.model_dump(mode="json"))
        return r


@dataclass
class PolicyContext:
    input: PolicyInput
    quote: Quote | None
    notes: list[str]


async def build_input(store: OpsStore, repo, gateway: MarketGateway, client_id: str, ticker: str,
                      qty: int | None, purpose: str, limit_price: float | None = None) -> PolicyContext:
    """Everything the policy engine needs, gathered by code: profile and portfolio from ops.db, prices and buying
    power from Alpaca, the asset from knowledge.db. A price that cannot be read stays None (never a guess), and the
    engine turns it into `not_evaluated`."""
    notes: list[str] = []
    client, profile = store.clients.get(client_id), store.clients.profile(client_id)
    asset = repo.company(ticker)
    quotes: dict[str, Quote | None] = {}

    async def price_of(t: str) -> Quote | None:
        if t not in quotes:
            try:
                quotes[t] = await gateway.quote(t)
            except (MarketUnavailable, MarketError) as e:
                quotes[t] = None
                notes.append(f"sin precio de mercado para {t}: {e}")
        return quotes[t]

    holdings = []
    for p in store.clients.positions(client_id):
        q = await price_of(p.ticker)
        holdings.append(Holding(asset=repo.company(p.ticker), qty=p.qty,
                                price=q.price if q else (p.avg_cost or None),
                                price_source="market" if q else "avg_cost"))

    def commitments(tickets: list[Ticket]) -> list[Commitment]:
        return [Commitment(asset=repo.company(t.ticker),
                           amount_usd=t.est_amount if t.est_amount is not None else t.qty * (t.est_price or 0))
                for t in tickets]

    buying_power = None
    try:
        buying_power = (await gateway.account()).buying_power
    except (MarketUnavailable, MarketError) as e:
        notes.append(f"sin poder de compra de la cuenta: {e}")

    quote = await price_of(asset.ticker)
    price = limit_price if limit_price is not None else (quote.price if quote else None)
    b = None
    if asset.asset_type == "stock" and gateway.available:
        try:
            b = compute_beta(await gateway.bars(asset.ticker), await gateway.bars(BENCHMARK))
        except (MarketUnavailable, MarketError) as e:
            notes.append(f"sin beta: {e}")
    now = store.now()
    x = PolicyInput(client=client, profile=profile, asset=asset, holdings=holdings,
                    cash_usd=store.clients.cash(client_id),
                    committed=commitments(store.orders.committed(client_id)),
                    bought_today=commitments(store.orders.bought_today(client_id, market_day(now))),
                    buying_power_usd=buying_power, price_usd=price, beta=b, qty=qty, purpose=purpose,
                    today=market_day(now))
    return PolicyContext(input=x, quote=quote, notes=notes)


async def revalidate(store: OpsStore, repo, gateway: MarketGateway, rules: PolicyRules,
                     ticket: Ticket) -> SuitabilityResult:
    """Suitability of a ticket again, with current prices and the orders sent since it was proposed."""
    limit = ticket.est_price if ticket.type == "limit" else None
    ctx = await build_input(store, repo, gateway, ticket.client_id, ticket.ticker, int(ticket.qty), "order", limit)
    return evaluate_traced(ctx.input, rules)


async def refresh(store: OpsStore, gateway: MarketGateway, ticket: Ticket) -> Ticket:
    """Ask Alpaca about an order left `accepted` (sent with the market closed) and record its outcome. Any other
    status is final or has no broker id to ask about. Raises MarketUnavailable or MarketError if Alpaca cannot say."""
    if ticket.status != "accepted" or not ticket.alpaca_order_id:
        return ticket
    view = await gateway.order(ticket.alpaca_order_id)
    status = view.status.lower()
    if store.orders.get(ticket.ticket_id).status != "accepted":      # another request recorded it meanwhile
        return store.orders.get(ticket.ticket_id)
    if status == "filled":
        store.orders.transition(ticket.ticket_id, "filled", actor="system")
        store.clients.apply_fill(ticket.ticket_id, view.filled_avg_price or ticket.est_price)
    elif status in DEAD:
        store.orders.transition(ticket.ticket_id, "canceled", actor="system", error=f"Alpaca: {status}")
    return store.orders.get(ticket.ticket_id)
