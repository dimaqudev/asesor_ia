"""HTTP API and web interface of the advisor (SPEC-api): validate, authenticate, translate. No business rules here.

  uv run python -m api                    local demo: simulated market and orders (see api/__main__.py)
  uv run uvicorn api.main:app             Alpaca paper, ORDER_MODE from .env; needs ASESORIA_API_KEY

One process only (`--workers 1`): the embedded Qdrant locks its folder and pending approvals live in memory.
Every /v1 route needs X-API-Key. There are no roles in the pilot: whoever holds the key also administers.
"""
from __future__ import annotations

import asyncio
import contextlib
import hmac
import mimetypes
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager
from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Query, Request
from fastapi.responses import FileResponse
from fastapi.security import APIKeyHeader
from fastapi.staticfiles import StaticFiles

from advisor.agent import Advisor, PendingApproval, TurnResult, open_advisor, pick_kb
from advisor.market import MarketError, MarketUnavailable
from advisor.orders import refresh
from advisor.policy import profile_expiry, profile_in_force
from api import errors
from api.errors import ApiError
from api.schemas import (
    ChatIn,
    ClientDetail,
    ClientIn,
    ClientOut,
    CompanyDetail,
    CompanyIn,
    ConversationOut,
    DecisionIn,
    FragmentOut,
    Health,
    OrderDetail,
    OrderOut,
    PortfolioIn,
    PositionIn,
    PositionOut,
    ProfileIn,
    ProfileOut,
    SearchIn,
    SearchOut,
    SessionDetail,
    SessionIn,
    SessionOut,
    SituationIn,
    ToolCallOut,
    TraceOut,
    TurnOut,
)
from common import tracing
from common.settings import get_settings
from knowledge import catalog
from knowledge.repo import Company, KnowledgeRepo, NoData
from ops.store import (
    OPS_DB,
    InvalidClientData,
    OpsStore,
    Position,
    Profile,
    Ticket,
    Turn,
    from_iso,
    market_day,
    seed_clients,
)
from rag.retrieval.fragments import to_fragments
from rag.retrieval.query_filters import Filters

STATIC = Path(__file__).with_name("static")
# Windows may map .js to text/plain in the registry, and browsers refuse such a module.
mimetypes.add_type("text/javascript", ".js")
PAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; "
                               "form-action 'none'",
    "X-Content-Type-Options": "nosniff", "Referrer-Policy": "no-referrer", "Cache-Control": "no-cache",
}
AdvisorFactory = Callable[[], AbstractAsyncContextManager[Advisor]]
api_key_header = APIKeyHeader(name="X-API-Key", auto_error=False)


async def authenticate(request: Request, key: Annotated[str | None, Depends(api_key_header)]) -> None:
    if not key or not hmac.compare_digest(key.encode(), request.app.state.api_key.encode()):
        raise ApiError(401, "unauthorized", "Falta la clave de acceso o no es correcta.")


def get_advisor(request: Request) -> Advisor:
    return request.app.state.advisor


Adv = Annotated[Advisor, Depends(get_advisor)]
v1 = APIRouter(prefix="/v1", dependencies=[Depends(authenticate)])


# ------------------------------------------------------------------------------------------- conversation
def _turn(t: Turn) -> dict:
    return {k: getattr(t, k) for k in TurnOut.model_fields}


def _result(r: TurnResult) -> TurnResult:
    """A technical failure is an HTTP error, unless an order is involved: the user must see what happened to it."""
    if r.kind != "error" or r.order or r.pending:
        return r
    reason = r.warnings[-1] if r.warnings else ""
    if reason.startswith("turn_timeout"):
        raise ApiError(504, "turn_timeout", "La respuesta tardó demasiado. Intenta con una pregunta más acotada.",
                       trace_id=r.trace_id)
    if reason.startswith("model_error"):
        raise ApiError(502, "model_error", "El modelo no respondió. Intenta de nuevo en un momento.",
                       trace_id=r.trace_id)
    raise ApiError(500, "internal_error", "Ocurrió un error interno.", trace_id=r.trace_id)


def _live_pending(adv: Advisor, session_id: str) -> PendingApproval | None:
    now = adv.store.now()
    return next((p for p in adv.pending_approvals(session_id) if now <= from_iso(p.expires_at)), None)


@v1.post("/sessions", status_code=201)
async def open_session(body: SessionIn, adv: Adv) -> SessionOut:
    return SessionOut(session_id=adv.open_session(body.client_id), client_id=body.client_id)


@v1.get("/sessions")
async def list_sessions(adv: Adv, client_id: str | None = None,
                        limit: Annotated[int, Query(ge=1, le=200)] = 50) -> list[ConversationOut]:
    return [ConversationOut(**c) for c in adv.store.turns.conversations(client_id, limit)]


@v1.get("/sessions/{session_id}")
async def get_session(session_id: str, adv: Adv) -> SessionDetail:
    return SessionDetail(session_id=session_id, client_id=adv.client_of(session_id),
                         turns=[TurnOut(**_turn(t)) for t in adv.store.turns.by_session(session_id)],
                         pending=_live_pending(adv, session_id))


@v1.post("/chat")
async def chat(body: ChatIn, adv: Adv) -> TurnResult:
    return _result(await adv.chat(body.session_id, body.message))


@v1.post("/approvals/{request_id}")
async def decide(request_id: str, body: DecisionIn, adv: Adv) -> TurnResult:
    pending = next((p for p in adv.pending_approvals(body.session_id) if p.request_id == request_id), None)
    if pending and adv.store.now() > from_iso(pending.expires_at):
        raise ApiError(410, "approval_expired", "Pasaron los 5 minutos para confirmar. La orden no se envió; pídela "
                                                "de nuevo para prepararla con el precio actual.")
    return _result(await adv.decide(body.session_id, request_id, body.approved))


def _order(t: Ticket) -> dict:
    return {k: getattr(t, k) for k in OrderOut.model_fields}


@v1.get("/orders/{ticket_id}")
async def get_order(ticket_id: str, adv: Adv) -> OrderDetail:
    ticket = adv.store.orders.get(ticket_id)
    with contextlib.suppress(MarketUnavailable, MarketError):       # then the last known status is the answer
        ticket = await refresh(adv.store, adv.gateway, ticket)
    return OrderDetail(**_order(ticket), checks=(ticket.checks or {}).get("checks", []),
                       events=adv.store.orders.events(ticket_id))


@v1.get("/traces/{trace_id}")
async def get_trace(trace_id: str, adv: Adv) -> TraceOut:
    t = adv.store.turns.get(trace_id)
    if t is None:
        raise ApiError(404, "not_found", "La traza no existe.")
    tools = [ToolCallOut(tool=c.tool, args=c.args, result=c.result_json, truncated=c.truncated, ms=c.ms,
                         error=c.error, ts=c.ts) for c in adv.store.tool_calls.by_trace(trace_id)]
    return TraceOut(**_turn(t), session_id=t.session_id, client_id=t.client_id, model=t.model, ms=t.ms,
                    input_tokens=t.input_tokens, output_tokens=t.output_tokens, usd_estimate=t.usd_estimate,
                    tools=tools)


@v1.post("/search")
async def search(body: SearchIn, request: Request, adv: Adv) -> SearchOut:
    r = adv.retriever.search(body.query, filters=Filters(ticker=body.ticker) if body.ticker else None)
    return SearchOut(abstain=r.abstain, degraded=bool(getattr(r, "degraded", False)),
                     fragments=[FragmentOut(**{k: getattr(f, k) for k in FragmentOut.model_fields})
                                for f in to_fragments(r)])


# ------------------------------------------------------------------------------------------- clients
def _profile(adv: Advisor, p: Profile) -> ProfileOut:
    return ProfileOut(profile=p.profile, score=p.score, questionnaire_date=p.questionnaire_date, version=p.version,
                      expires=profile_expiry(p, adv.rules).isoformat(),
                      current=profile_in_force(p, adv.rules, market_day(adv.store.now())))


def _client(adv: Advisor, client_id: str) -> dict:
    repo = adv.store.clients
    c, p, cash = repo.get(client_id), repo.profile(client_id), repo.cash(client_id)
    cost = sum(x.qty * x.avg_cost for x in repo.positions(client_id))
    return {**c.__dict__, "profile": _profile(adv, p) if p else None, "cash_usd": cash,
            "cost_total_usd": round(cash + cost, 2)}


def _client_detail(adv: Advisor, client_id: str) -> ClientDetail:
    repo = adv.store.clients
    return ClientDetail(
        **_client(adv, client_id), portfolio_version=repo.portfolio_version(client_id),
        positions=[PositionOut(ticker=x.ticker, qty=x.qty, avg_cost=x.avg_cost, cost_usd=round(x.qty * x.avg_cost, 2))
                   for x in repo.positions(client_id)],
        profiles=[_profile(adv, p) for p in repo.profiles(client_id)],
        orders=[OrderOut(**_order(t)) for t in adv.store.orders.by_client(client_id)])


def _positions(adv: Advisor, rows: list[PositionIn]) -> list[Position]:
    if len({p.ticker for p in rows}) != len(rows):
        raise InvalidClientData("hay un activo repetido en la cartera: junta sus cantidades en una sola fila")
    for p in rows:
        adv.repo.company(p.ticker)              # UnknownTicker: the engine could not judge a portfolio with it
    return [Position(ticker=p.ticker, qty=p.qty, avg_cost=p.avg_cost) for p in rows]


@v1.get("/clients")
async def list_clients(adv: Adv) -> list[ClientOut]:
    return [ClientOut(**_client(adv, c.client_id)) for c in adv.store.clients.all()]


@v1.post("/clients", status_code=201)
async def create_client(body: ClientIn, adv: Adv) -> ClientDetail:
    c = adv.store.clients.create(**body.model_dump(exclude={"profile", "positions"}), **body.profile.model_dump(),
                                 positions=_positions(adv, body.positions))
    return _client_detail(adv, c.client_id)


@v1.get("/clients/{client_id}")
async def get_client(client_id: str, adv: Adv) -> ClientDetail:
    return _client_detail(adv, client_id)


@v1.put("/clients/{client_id}")
async def update_client(client_id: str, body: SituationIn, adv: Adv) -> ClientDetail:
    adv.store.clients.update(client_id, **body.model_dump())
    return _client_detail(adv, client_id)


@v1.post("/clients/{client_id}/profiles", status_code=201)
async def add_profile(client_id: str, body: ProfileIn, adv: Adv) -> ClientDetail:
    adv.store.clients.add_profile(client_id, **body.model_dump())
    return _client_detail(adv, client_id)


@v1.put("/clients/{client_id}/portfolio")
async def set_portfolio(client_id: str, body: PortfolioIn, adv: Adv) -> ClientDetail:
    adv.store.clients.set_portfolio(client_id, cash_usd=body.cash_usd, expected=body.version,
                                    positions=_positions(adv, body.positions))
    return _client_detail(adv, client_id)


# ------------------------------------------------------------------------------------------- companies
@v1.get("/companies")
async def list_companies(adv: Adv) -> list[Company]:
    return adv.repo.companies()


@v1.get("/companies/{ticker}")
async def get_company(ticker: str, adv: Adv) -> CompanyDetail:
    company = adv.repo.company(ticker)
    ficha, risks = None, []
    with contextlib.suppress(NoData):
        ficha = adv.repo.ficha(ticker)
        risks = adv.repo.riesgos(ticker)
    return CompanyDetail(company=company, ficha=ficha, risks=risks)


@v1.put("/companies/{ticker}")
async def update_company(ticker: str, body: CompanyIn, request: Request, adv: Adv) -> CompanyDetail:
    company = adv.repo.company(ticker)
    if not isinstance(adv.repo, KnowledgeRepo):
        raise ApiError(409, "conflict", "La base de empresas no está construida: ejecuta knowledge.build primero.")
    # seconds of CPU: in a thread, so conversations keep going
    built = await asyncio.to_thread(request.app.state.edit_asset, company.ticker, body.model_dump())
    if built:
        adv.kb_hash = built.build_hash
    return await get_company(company.ticker, adv)


# ------------------------------------------------------------------------------------------- application
@contextlib.asynccontextmanager
async def default_advisor(market: str, order_mode: str | None, kb: str, db: Path) -> AsyncIterator[Advisor]:
    settings = get_settings()
    tracing.setup_langsmith(settings)
    store = OpsStore(db)
    try:
        seed_clients(store)                                         # adds the simulated clients that are missing
        async with open_advisor(settings, store, market=market, kb=pick_kb(kb), order_mode=order_mode) as adv:
            yield adv
    finally:
        tracing.flush()
        store.close()


def create_app(*, api_key: str | None = None, market: str = "alpaca", order_mode: str | None = None,
               kb: str = "auto", db: Path = OPS_DB, advisor_factory: AdvisorFactory | None = None,
               edit_asset: Callable = catalog.edit_asset) -> FastAPI:
    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        app.state.api_key = api_key or get_settings().require("asesoria_api_key")      # no key, no service
        app.state.edit_asset = edit_asset
        factory = advisor_factory or (lambda: default_advisor(market, order_mode, kb, db))
        async with factory() as advisor:
            app.state.advisor = advisor
            yield

    # No HTTP spans: they would sit above the turn and hide its conversation in LangSmith (common/tracing.py).
    app = FastAPI(title="AsesorIA", version="1.0.0", lifespan=lifespan,
                  telemetry={"tracing": False, "operation_spans": False},
                  description="Asesor de inversiones con citas, reglas de idoneidad y confirmación humana.")
    errors.install(app)
    app.include_router(v1)

    @app.get("/health")
    async def health(adv: Adv) -> Health:
        real = isinstance(adv.repo, KnowledgeRepo)
        state = "simulado" if market == "fake" else "alpaca" if adv.gateway.available else "no_disponible"
        return Health(status="ok" if real and state != "no_disponible" else "degraded", index=real, knowledge_db=real,
                      ops_db=True, market=state, order_mode=adv.order_mode, model=adv.model)

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")

    @app.middleware("http")
    async def page_headers(request: Request, call_next):
        response = await call_next(request)
        if request.url.path == "/" or request.url.path.startswith("/static/"):
            response.headers.update(PAGE_HEADERS)
        return response

    return app


app = create_app()
