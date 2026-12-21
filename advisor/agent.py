"""Advisor: one Microsoft Agent Framework agent that decides by itself when to use the documents, the local tools
or the market (Alpaca MCP), and when to propose an order. Every decision is recorded (SPEC-advisor-agent).

What the code guarantees whatever the LLM says:
  * no order reaches the user's screen without a valid ticket (precheck), and none reaches Alpaca without the user's
    approval plus an approved ticket with identical arguments (OrderGuard);
  * suitability is decided by the policy engine, prices come from the gateway, the client is the session's;
  * the answer is validated (citations, disclaimer, no-evidence sentence) and the turn is logged with its tools.

Sessions: the MAF session, the citation registry and the turn number are saved in ops.sessions after every turn, so
a conversation survives a restart. Pending approvals live in memory only: after a restart the ticket simply expires.
One turn at a time per session (asyncio.Lock); the API runs a single process.
"""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, NamedTuple

import yaml
from agent_framework import Agent, AgentSession, Content, Message
from pydantic import BaseModel, ConfigDict

from advisor.context import Evidence, TurnContext, current, reset_current, set_current
from advisor.market import MarketGateway
from advisor.middleware import Audit, Limits, OrderGuard, Untrusted
from advisor.orders import OrderBlocked, precheck, revalidate
from advisor.policy import PolicyRules, load_rules
from advisor.tools.client import make_client_tools
from advisor.tools.knowledge import make_knowledge_tools
from advisor.validator import DISCLAIMER, validate
from common import tracing
from common.hashing import stable_hash
from common.paths import CONFIG, DATA, INDEXES
from ops.store import OpsStore, from_iso

log = logging.getLogger(__name__)

PROMPT_PATH = Path(__file__).with_name("prompts") / "advisor_v1.md"
MAX_TOOL_CALLS = 16        # an opportunity analysis of three assets needs about 13
TURN_BUDGET_S = 90.0
MAX_OUTPUT_TOKENS = 4096          # per model call; the Anthropic client's own default (1024) cuts long answers
LLM_RETRIES = 2
RETRYABLE_STATUS = {408, 409, 429, 500, 502, 503, 504, 529}
ORDER_TOOL = "place_stock_order"
SYSTEM_NOTE = "[sistema] "
CUT_NOTE = ("La respuesta se cortó porque llegó a su longitud máxima. Escribe «continúa» o haz una pregunta más "
            "acotada.")

Kind = Literal["answer", "insufficient_evidence", "pending_approval", "order_result", "error"]


# ------------------------------------------------------------------------------------------------ contract
class Citation(BaseModel):
    model_config = ConfigDict(extra="allow")
    id: str


class PendingApproval(BaseModel):
    request_id: str
    ticket_id: str
    summary: str
    symbol: str
    qty: float
    type: str
    limit_price: float | None
    est_price: float | None
    est_amount: float | None
    checks: list[dict]
    expires_at: str


class OrderView(BaseModel):
    ticket_id: str
    status: str
    order_id: str | None = None
    symbol: str | None = None
    qty: float | None = None
    filled_avg_price: float | None = None
    simulated: bool = False
    uncertain: bool = False
    error: str | None = None


class TurnResult(BaseModel):
    trace_id: str
    kind: Kind
    reply: str
    citations: list[Citation] = []
    pending: PendingApproval | None = None
    order: OrderView | None = None
    degraded: list[str] = []
    warnings: list[str] = []
    otel_trace_id: str | None = None          # the turn's trace in LangSmith (None when tracing is off)


class AdvisorError(Exception):
    code = "error"


class UnknownSession(AdvisorError, KeyError):
    code = "not_found"


class ApprovalNotFound(AdvisorError, KeyError):
    code = "not_found"


class AlreadyDecided(AdvisorError):
    code = "already_decided"


class SessionBusy(AdvisorError):
    code = "session_busy"


class ApprovalPending(AdvisorError):
    code = "approval_pending"

    def __init__(self, request_id: str):
        super().__init__(f"hay una orden por confirmar: {request_id}")
        self.request_id = request_id


# ------------------------------------------------------------------------------------------------ state
@dataclass
class _Pending:
    request: Content
    ticket_id: str
    expires_at: str


@dataclass
class _Session:
    session_id: str
    client_id: str
    maf: AgentSession
    evidence: Evidence
    turn: int = 0
    pending: dict[str, _Pending] = field(default_factory=dict)
    decided: set[str] = field(default_factory=set)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _retryable(e: Exception) -> bool:
    status = getattr(e, "status_code", None) or getattr(getattr(e, "response", None), "status_code", None)
    if status in RETRYABLE_STATUS:
        return True
    text = f"{type(e).__name__} {e}".lower()
    return any(s in text for s in ("ratelimit", "rate limit", "overloaded", "timeout", "temporarily", "529"))


def _deny(p: _Pending, note: str) -> Message:
    return Message("user", [p.request.to_function_approval_response(False), Content.from_text(SYSTEM_NOTE + note)])


def _usage(resp: Any) -> tuple[int, int]:
    u = getattr(resp, "usage_details", None) or {}
    return int(u.get("input_token_count") or 0), int(u.get("output_token_count") or 0)


@dataclass
class _Usage:
    """Tokens of every model call of one turn."""
    tokens_in: int = 0
    tokens_out: int = 0

    def add(self, resp: Any) -> None:
        i, o = _usage(resp)
        self.tokens_in, self.tokens_out = self.tokens_in + i, self.tokens_out + o

    def usd(self, per_mtok: dict | None) -> float | None:
        if not per_mtok:
            return None
        return round(self.tokens_in / 1e6 * float(per_mtok.get("input", 0))
                     + self.tokens_out / 1e6 * float(per_mtok.get("output", 0)), 6)


class _Reply(NamedTuple):
    reply: str
    citations: list[dict]
    warnings: list[str]
    kind: Kind


def _final_text(resp: Any, ctx: TurnContext) -> str:
    text = resp.text or ""
    if resp.finish_reason == "length":
        # the user must know the answer is incomplete; a list marker left alone is noise
        text = f"{re.sub(r'\n[ \t]*(?:[-*•]|\d+[.)])[ \t]*$', '', text.rstrip())}\n\n{CUT_NOTE}".strip()
        ctx.warnings.append("respuesta cortada por el límite de tokens de salida")
    return text


def _error_reply(error: str) -> _Reply:
    reply = ("La respuesta tardó demasiado y se interrumpió. Intenta con una pregunta más acotada."
             if error.startswith("turn_timeout") else
             "No pude completar la respuesta por un error técnico. Intenta de nuevo en un momento.")
    return _Reply(f"{reply}\n\n{DISCLAIMER}", [], [error], "error")


def load_advisor_config() -> dict:
    path = CONFIG / "runtime.yaml"
    doc = yaml.safe_load(path.read_text(encoding="utf-8")) if path.exists() else {}
    return (doc or {}).get("advisor") or {}


# ------------------------------------------------------------------------------------------------ advisor
class Advisor:
    def __init__(self, *, chat_client: Any, store: OpsStore, repo: Any, retriever: Any, gateway: MarketGateway,
                 market_tools: Any = (), order_mode: str = "live_paper", rules: PolicyRules | None = None,
                 model: str | None = None, prompt_path: Path = PROMPT_PATH, index_id: str | None = None,
                 kb_hash: str | None = None, usd_per_mtok: dict | None = None, max_tool_calls: int = MAX_TOOL_CALLS,
                 turn_budget_s: float = TURN_BUDGET_S, llm_retries: int = LLM_RETRIES):
        self.store, self.repo, self.retriever, self.gateway = store, repo, retriever, gateway
        self.rules = rules or load_rules()
        self.order_mode = order_mode
        self.instructions = prompt_path.read_text(encoding="utf-8")
        self.prompt_hash = stable_hash(self.instructions)
        self.model = model or getattr(chat_client, "model_id", None) or getattr(chat_client, "model", None)
        self.index_id, self.kb_hash = index_id, kb_hash
        cfg = load_advisor_config()
        self.usd_per_mtok = usd_per_mtok if usd_per_mtok is not None else cfg.get("usd_per_mtok")
        self.max_tool_calls, self.turn_budget_s, self.llm_retries = max_tool_calls, turn_budget_s, llm_retries
        gateway.on_call = self._log_gateway

        fic = getattr(chat_client, "function_invocation_configuration", None)
        if isinstance(fic, dict):
            fic["max_function_calls"] = max_tool_calls + 2   # Limits answers the extra ones with a ToolError
            fic["max_duration_seconds"] = turn_budget_s
            fic["disable_approval_response_binding"] = False
        market = market_tools if isinstance(market_tools, list | tuple) else [market_tools]
        tools = [*make_knowledge_tools(repo, retriever), *make_client_tools(store, repo, gateway, self.rules),
                 *market]
        self.agent = Agent(client=chat_client, name="asesoria", instructions=self.instructions, tools=tools,
                           default_options={"max_tokens": MAX_OUTPUT_TOKENS},
                           middleware=[Untrusted(), Audit(store), Limits(), OrderGuard(store, order_mode)])
        self._sessions: dict[str, _Session] = {}

    # ---------------------------------------------------------------- sessions
    def open_session(self, client_id: str) -> str:
        self.store.clients.get(client_id)                     # UnknownClient if it does not exist
        session_id = uuid.uuid4().hex
        sess = _Session(session_id, client_id, self.agent.create_session(session_id=session_id), Evidence())
        self._sessions[session_id] = sess
        self._save(sess)
        return session_id

    def _save(self, sess: _Session) -> None:
        self.store.sessions.save(sess.session_id, sess.client_id, {
            "maf": sess.maf.to_dict(), "evidence": sess.evidence.to_dict(), "turn": sess.turn,
            "prompt_hash": self.prompt_hash})

    def _load(self, session_id: str) -> _Session:
        if session_id in self._sessions:
            return self._sessions[session_id]
        state = self.store.sessions.load(session_id)
        row = self.store.conn.execute("SELECT client_id FROM sessions WHERE session_id = ?", (session_id,)).fetchone()
        if state is None or row is None or not row[0]:
            raise UnknownSession(session_id)
        sess = _Session(session_id, row[0], AgentSession.from_dict(state["maf"]), Evidence(state.get("evidence")),
                        turn=int(state.get("turn", 0)))
        self._sessions[session_id] = sess
        return sess

    def client_of(self, session_id: str) -> str:
        return self._load(session_id).client_id

    def pending_of(self, session_id: str) -> list[str]:
        return list(self._load(session_id).pending)

    def pending_approvals(self, session_id: str) -> list[PendingApproval]:
        """The orders waiting for the user, expired ones included, so a reloaded page can show its card again."""
        return [self._pending_view(p.request) for p in self._load(session_id).pending.values()]

    # ---------------------------------------------------------------- public turns
    async def chat(self, session_id: str, message: str) -> TurnResult:
        sess = self._load(session_id)
        if sess.lock.locked():
            raise SessionBusy(session_id)
        async with sess.lock:
            now = self.store.now()
            live = [rid for rid, p in sess.pending.items() if now <= from_iso(p.expires_at)]
            if live:
                raise ApprovalPending(live[0])
            contents: list[Content] = []
            for rid, p in list(sess.pending.items()):           # expired approvals: discard, then continue
                self._expire(p.ticket_id)
                contents.append(p.request.to_function_approval_response(False))
                sess.decided.add(rid)
                sess.pending.pop(rid)
            if contents:
                contents.append(Content.from_text(f"{SYSTEM_NOTE}La confirmación anterior venció; la orden no se "
                                                  "ejecutó."))
            contents.append(Content.from_text(message))

            async def prepare() -> Message:
                return Message("user", contents)
            return await self._turn(sess, message, prepare)

    async def decide(self, session_id: str, request_id: str, approved: bool) -> TurnResult:
        sess = self._load(session_id)
        if request_id in sess.decided:
            raise AlreadyDecided(request_id)
        if request_id not in sess.pending:
            raise ApprovalNotFound(request_id)
        if sess.lock.locked():
            raise SessionBusy(session_id)
        async with sess.lock:
            if request_id in sess.decided:
                raise AlreadyDecided(request_id)
            p = sess.pending.pop(request_id)
            sess.decided.add(request_id)

            async def prepare() -> Message:
                return await self._decision(p, approved)
            return await self._turn(sess, f"[confirmación {request_id}: {'aprobada' if approved else 'rechazada'}]",
                                    prepare, decision_ticket=p.ticket_id)

    # ---------------------------------------------------------------- internals
    def _expire(self, ticket_id: str) -> None:
        t = self.store.orders.get(ticket_id)
        if t.status == "proposed":
            if t.is_expired(self.store.now()):
                self.store.orders.transition(ticket_id, "expired", actor="system")
            else:
                self.store.orders.transition(ticket_id, "rejected", actor="system", error="descartada")

    async def _decision(self, p: _Pending, approved: bool) -> Message:
        """Runs inside the turn context: record the user's decision on the ticket and build the approval response.
        Expiry and suitability are checked again before an approval is let through."""
        with tracing.span("order.decision", "chain", inputs={"approved": approved}, ticket_id=p.ticket_id) as sp:
            msg = await self._decide_ticket(p, approved)
            t = self.store.orders.get(p.ticket_id)
            sp.set(approved=approved, ticket_status=t.status, ticket_error=t.error)
            sp.outputs({"ticket_status": t.status, "error": t.error})
            return msg

    async def _decide_ticket(self, p: _Pending, approved: bool) -> Message:
        orders, ticket = self.store.orders, self.store.orders.get(p.ticket_id)
        if not approved:
            if ticket.status == "proposed":
                orders.transition(ticket.ticket_id, "rejected", actor="user")
            note = "El usuario rechazó la orden en la interfaz. No se envió nada a Alpaca."
            return _deny(p, note)
        if ticket.status != "proposed" or ticket.is_expired(self.store.now()):
            if ticket.status == "proposed":
                orders.transition(ticket.ticket_id, "expired", actor="system")
            note = ("La confirmación llegó después de los 5 minutos: la orden venció y no se envió. Si el usuario "
                    "aún la quiere, prepara la orden de nuevo con el precio actualizado.")
            return _deny(p, note)
        r = await revalidate(self.store, self.repo, self.gateway, self.rules, ticket)
        if r.verdict != "suitable":
            failed = "; ".join(f"{c.rule_id}: {c.detail}" for c in r.checks if c.status in ("fail", "not_evaluated"))
            orders.transition(ticket.ticket_id, "rejected", actor="system",
                              error=f"revalidación: {r.verdict}: {failed}"[:500])
            note = (f"Al confirmar, la orden se volvió a evaluar con precios y órdenes actuales y ya no es idónea "
                    f"({r.verdict}): {failed}. No se envió. Explícalo al usuario.")
            return _deny(p, note)
        orders.transition(ticket.ticket_id, "approved", actor="user")
        return Message("user", [p.request.to_function_approval_response(True)])

    def _log_gateway(self, tool: str, args: dict, result: Any, ms: float, error: str | None) -> None:
        try:
            ctx = current()
        except RuntimeError:
            return
        self.store.tool_calls.add(ctx.trace_id, ctx.session_id, ctx.turn, tool, args, result, ms, error)
        if result is not None:
            ctx.outputs.append(str(result))

    def _screen(self, sess: _Session, resp: Any, ctx: TurnContext) -> tuple[list[Content], list[Content], list[str]]:
        """Approval requests -> (kept for the user, auto-rejected responses, reasons). One order at a time."""
        keep: list[Content] = []
        rejected: list[Content] = []
        reasons: list[str] = []
        for req in resp.user_input_requests or []:
            if req.type != "function_approval_request" or req.function_call is None:
                continue
            call = req.function_call
            args = call.parse_arguments() if hasattr(call, "parse_arguments") else call.arguments
            if isinstance(args, str):
                args = json.loads(args or "{}")
            reason = None
            if call.name != ORDER_TOOL:
                reason = f"la herramienta {call.name} no admite aprobación en el piloto"
            elif keep:
                reason = "solo se puede confirmar una orden a la vez"
            else:
                try:
                    precheck(self.store, sess.session_id, dict(args or {}))
                except OrderBlocked as e:
                    reason = str(e)
            if reason:
                tracing.current().span.add_event("order_auto_rejected", {"tool": call.name, "reason": reason,
                                                                         "arguments": json.dumps(args, default=str)})
                rejected.append(req.to_function_approval_response(False))
                reasons.append(reason)
                ctx.blocked_orders.append(reason)
            else:
                keep.append(req)
        return keep, rejected, reasons

    def _pending_view(self, req: Content) -> PendingApproval:
        args = req.function_call.arguments
        args = json.loads(args) if isinstance(args, str) else dict(args or {})
        t = self.store.orders.get(args["client_order_id"])
        checks = (t.checks or {}).get("checks", [])
        what = f"Compra de {t.qty:g} {t.ticker} ({t.type}"
        what += f", límite USD {t.est_price:,.2f})" if t.type == "limit" else ")"
        if t.est_amount is not None:
            what += f" por aprox. USD {t.est_amount:,.2f}"
        return PendingApproval(request_id=req.id, ticket_id=t.ticket_id, summary=what, symbol=t.ticker, qty=t.qty,
                               type=t.type, limit_price=t.est_price if t.type == "limit" else None,
                               est_price=t.est_price, est_amount=t.est_amount,
                               checks=[{"rule_id": c.get("rule_id"), "status": c.get("status"),
                                        "detail": c.get("detail")} for c in checks],
                               expires_at=t.expires_at)

    async def _turn(self, sess: _Session, log_message: str, prepare: Callable[[], Awaitable[Message]],
                    decision_ticket: str | None = None) -> TurnResult:
        """One turn = one LangSmith trace, grouped by session (thread) and with the ops.db trace_id as metadata."""
        name = "confirmación" if decision_ticket else "turno"
        with tracing.span(name, "chain", inputs=tracing.message("user", log_message), root=True,
                          tags=[sess.client_id], session_id=sess.session_id, thread_id=sess.session_id,
                          client_id=sess.client_id, turn=sess.turn + 1, model=self.model,
                          prompt_hash=self.prompt_hash,
                          order_mode=self.order_mode) as sp:
            result = await self._run_turn(sess, log_message, prepare, decision_ticket, sp)
            sp.set(ops_trace_id=result.trace_id, kind=result.kind, degraded=",".join(result.degraded) or None,
                   citations=",".join(c.id for c in result.citations) or None,
                   warnings=result.warnings or None, ticket_id=result.pending.ticket_id if result.pending else None,
                   order_status=result.order.status if result.order else None)
            sp.outputs(tracing.message("assistant", result.reply, **result.model_dump(
                mode="json", include={"pending", "order"}, exclude_none=True)))
            return result

    async def _run_turn(self, sess: _Session, log_message: str, prepare: Callable[[], Awaitable[Message]],
                        decision_ticket: str | None, sp: tracing.Traced) -> TurnResult:
        ctx = TurnContext(trace_id=uuid.uuid4().hex, session_id=sess.session_id, client_id=sess.client_id,
                          turn=sess.turn + 1, evidence=sess.evidence, max_calls=self.max_tool_calls,
                          budget_s=self.turn_budget_s)
        token = set_current(ctx)
        t0 = time.perf_counter()
        usage = _Usage()
        snapshot = sess.maf.to_dict()
        pending: PendingApproval | None = None
        error: str | None = None
        text = ""
        try:
            resp, error = await self._call_model(sess, await prepare(), ctx, sp, snapshot)
            if resp is not None:
                text, pending = await self._settle(sess, resp, ctx, usage)
        except TimeoutError as e:
            error = "turn_timeout"
            sp.fail(f"el turno superó {self.turn_budget_s:g} s", e, code="turn_timeout")
        except Exception as e:  # noqa: BLE001 - never leak a stack trace to the user
            log.exception("turn failed")
            error = f"internal_error: {type(e).__name__}"
            sp.fail(f"{type(e).__name__}: {e}", e, code="internal_error")
        finally:
            reset_current(token)

        if error:
            sess.maf = AgentSession.from_dict(snapshot) if pending is None else sess.maf
            out = _error_reply(error)
        else:
            out = self._validated(text, pending, ctx, decision_ticket)
        return self._finish(sess, ctx, log_message, decision_ticket, pending, out, usage, t0, sp)

    async def _call_model(self, sess: _Session, message: Message, ctx: TurnContext, sp: tracing.Traced,
                          snapshot: dict) -> tuple[Any, str | None]:
        """Run the agent -> (response, error). A transient LLM failure is retried from the session as it was before
        the turn, but never once an order went out."""
        for attempt in range(self.llm_retries + 1):
            try:
                return await asyncio.wait_for(self.agent.run(message, session=sess.maf), self.turn_budget_s), None
            except TimeoutError as e:
                sp.fail(f"el turno superó {self.turn_budget_s:g} s", e, code="turn_timeout")
                return None, "turn_timeout"
            except Exception as e:  # noqa: BLE001 - LLM or framework failure
                if attempt < self.llm_retries and _retryable(e) and ORDER_TOOL not in ctx.tools_used:
                    log.warning("LLM call failed (%s), retrying", type(e).__name__)
                    sp.span.add_event("llm_retry", {"attempt": attempt + 1,
                                                    "error": f"{type(e).__name__}: {e}"[:500]})
                    sp.span.record_exception(e)
                    sess.maf = AgentSession.from_dict(snapshot)
                    await asyncio.sleep(0.5 * (attempt + 1))
                    continue
                log.exception("turn failed")
                sp.fail(f"{type(e).__name__}: {e}", e, code="model_error")
                return None, f"model_error: {type(e).__name__}"
        return None, None

    async def _settle(self, sess: _Session, resp: Any, ctx: TurnContext,
                      usage: _Usage) -> tuple[str, PendingApproval | None]:
        """Auto-reject the approval requests the user must not see (the model gets a chance to recover), then keep
        at most one order for the user -> (final text, pending approval)."""
        usage.add(resp)
        for _ in range(3):
            keep, rejected, reasons = self._screen(sess, resp, ctx)
            if not rejected:
                break
            note = Content.from_text(SYSTEM_NOTE + "Orden rechazada automáticamente, el usuario no la vio: "
                                     + "; ".join(reasons) + ". Usa preparar_orden y sus argumentos exactos.")
            resp = await asyncio.wait_for(self.agent.run(Message("user", [*rejected, note]), session=sess.maf),
                                          self.turn_budget_s)
            usage.add(resp)
        else:
            keep = []
        text = _final_text(resp, ctx)
        if not keep:
            return text, None
        req = keep[0]
        pending = self._pending_view(req)
        sess.pending[req.id] = _Pending(req, pending.ticket_id, pending.expires_at)
        return text, pending

    def _validated(self, text: str, pending: PendingApproval | None, ctx: TurnContext,
                   decision_ticket: str | None) -> _Reply:
        if pending and not text.strip():
            text = f"Preparé la orden: {pending.summary}. Confírmala o recházala en la interfaz."
        with tracing.span("validate", "chain", inputs={"reply": text}) as vs:
            v = validate(text, ctx)
            vs.set(warnings=v.warnings or None, insufficient=v.insufficient,
                   citations=",".join(c["id"] for c in v.citations) or None)
            vs.outputs({"reply": v.reply})
        kind: Kind = ("pending_approval" if pending else "order_result" if ctx.order or decision_ticket
                      else "insufficient_evidence" if v.insufficient else "answer")
        return _Reply(v.reply, v.citations, v.warnings, kind)

    def _finish(self, sess: _Session, ctx: TurnContext, log_message: str, decision_ticket: str | None,
                pending: PendingApproval | None, out: _Reply, usage: _Usage, t0: float,
                sp: tracing.Traced) -> TurnResult:
        """Record the turn (trace, session, ops.db) and build its result."""
        order = self._order_view(ctx, decision_ticket)
        warnings = [*ctx.warnings, *out.warnings, *(f"orden bloqueada: {b}" for b in ctx.blocked_orders)]
        ms = round((time.perf_counter() - t0) * 1000, 1)
        usd = usage.usd(self.usd_per_mtok)
        sp.usage(usage.tokens_in, usage.tokens_out)
        sp.set(ms=ms, usd_estimate=usd, tool_calls=len(ctx.tools_used), tools=",".join(ctx.tools_used) or None)
        sess.turn = ctx.turn
        self._save(sess)
        self.store.turns.add(trace_id=ctx.trace_id, session_id=sess.session_id, turn=ctx.turn,
                             client_id=sess.client_id, message=log_message, reply=out.reply, kind=out.kind,
                             citations=out.citations, model=self.model, prompt_hash=self.prompt_hash,
                             index_id=self.index_id, kb_hash=self.kb_hash, input_tokens=usage.tokens_in,
                             output_tokens=usage.tokens_out, ms=ms, usd_estimate=usd, warnings=warnings)
        return TurnResult(trace_id=ctx.trace_id, kind=out.kind, reply=out.reply,
                          citations=[Citation(**c) for c in out.citations], pending=pending, order=order,
                          degraded=sorted(ctx.degraded), warnings=warnings, otel_trace_id=tracing.current_trace_id())

    def _order_view(self, ctx: TurnContext, decision_ticket: str | None) -> OrderView | None:
        if ctx.order:
            o = ctx.order
            return OrderView(ticket_id=o["ticket_id"], status=o["status"], order_id=o.get("order_id"),
                             symbol=o.get("symbol"), qty=o.get("qty"), filled_avg_price=o.get("filled_avg_price"),
                             simulated=bool(o.get("simulated")), uncertain=bool(o.get("uncertain")),
                             error=o.get("error"))
        if decision_ticket:
            t = self.store.orders.get(decision_ticket)
            return OrderView(ticket_id=t.ticket_id, status=t.status, order_id=t.alpaca_order_id, symbol=t.ticker,
                             qty=t.qty, error=t.error)
        return None


# ------------------------------------------------------------------------------------------------ production wiring
def pick_kb(choice: str) -> str:
    """"auto" -> "real" when knowledge.db and the adopted index are on disk, else "offline"."""
    if choice != "auto":
        return choice
    try:
        from rag.retrieval.pipeline import load_runtime
        built = (DATA / "knowledge.db").exists() and (INDEXES / str(load_runtime().get("index_id"))).exists()
    except Exception:  # noqa: BLE001
        built = False
    return "real" if built else "offline"


@contextlib.asynccontextmanager
async def open_advisor(settings=None, store: OpsStore | None = None, *, market: str = "alpaca", kb: str = "real",
                       order_mode: str | None = None, chat_client: Any = None) -> AsyncIterator[Advisor]:
    """The advisor wired to its dependencies.

    market  "alpaca": the Alpaca MCP server (paper); if it does not start, the advisor runs degraded (documents and
            figures only, orders disabled). "fake": advisor/sim/fake_alpaca, no keys.
    kb      "real": knowledge.db and the adopted retrieval index. "offline": catalog + policies (advisor/sim).
    """
    from agent_framework_anthropic import AnthropicClient

    from common.settings import get_settings
    from rag.retrieval.pipeline import load_runtime

    s = settings or get_settings()
    client = chat_client or AnthropicClient(model=s.anthropic_chat_model, api_key=s.require("anthropic_api_key"))
    if kb == "real":
        from knowledge.repo import KnowledgeRepo
        from rag.retrieval.pipeline import Retriever
        repo, retriever = KnowledgeRepo(), Retriever.from_runtime()
        index_id = load_runtime().get("index_id")
    else:
        from advisor.sim.offline import OfflineRepo, OfflineRetriever
        repo, retriever, index_id = OfflineRepo(), OfflineRetriever(), "offline"
    own_store = store is None
    store = store or OpsStore()
    kb_hash = None
    if kb == "real":
        with contextlib.suppress(Exception):
            import sqlite3

            from knowledge.build import KNOWLEDGE_DB
            con = sqlite3.connect(f"{KNOWLEDGE_DB.resolve().as_uri()}?mode=ro", uri=True)
            kb_hash = con.execute("SELECT build_hash FROM meta").fetchone()[0]
            con.close()
    async with contextlib.AsyncExitStack() as stack:
        if market == "fake":
            from advisor.sim.fake_alpaca import FakeAlpaca
            fake = FakeAlpaca(today=store.now().date())
            gateway, market_tools = MarketGateway(fake.call, clock=store.clock), fake.tools()
        else:
            from advisor.mcp_alpaca import make_alpaca_tool
            alpaca = None
            try:
                alpaca = await stack.enter_async_context(make_alpaca_tool(s))
            except Exception as e:  # noqa: BLE001 - degraded mode, reported in every turn
                log.warning("Alpaca MCP did not start, running without market data: %s", type(e).__name__)
            gateway = MarketGateway((lambda name, args: alpaca.call_tool(name, **args)) if alpaca else None,
                                    clock=store.clock)
            market_tools = [alpaca] if alpaca else []
        try:
            yield Advisor(chat_client=client, store=store, repo=repo, retriever=retriever, gateway=gateway,
                          market_tools=market_tools, order_mode=order_mode or s.order_mode,
                          model=getattr(client, "model_id", None) or s.anthropic_chat_model, index_id=index_id,
                          kb_hash=kb_hash)
        finally:
            retriever.close()
            if own_store:
                store.close()
