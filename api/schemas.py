"""Request and response models of the API. Ranges here only keep nonsense out; business rules (which profile a score
gives, whether a purchase is suitable) belong to knowledge.ops and advisor.policy."""
from __future__ import annotations

from datetime import date
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints

from advisor.agent import PendingApproval
from knowledge.repo import Company, Ficha, RiskFactor

Text80 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=80)]
Text400 = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=400)]
Ticker = Annotated[str, StringConstraints(strip_whitespace=True, to_upper=True, pattern=r"^[A-Za-z.]{1,10}$")]
Money = Annotated[float, Field(ge=0, le=1e9, allow_inf_nan=False)]
ProfileName = Literal["conservador", "moderado", "agresivo"]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ------------------------------------------------------------------------------------------- conversation
class Health(BaseModel):
    status: Literal["ok", "degraded"]
    index: bool
    knowledge_db: bool
    ops_db: bool
    market: Literal["alpaca", "simulado", "no_disponible"]
    order_mode: Literal["live_paper", "dry_run"]
    model: str | None


class SessionIn(_In):
    client_id: Annotated[str, Field(min_length=1, max_length=20)]


class SessionOut(BaseModel):
    session_id: str
    client_id: str


class ConversationOut(SessionOut):
    title: str
    turns: int
    last_ts: str


class TurnOut(BaseModel):
    trace_id: str
    turn: int
    kind: str
    message: str
    reply: str
    citations: list[dict[str, Any]]
    warnings: list[str]
    ts: str


class SessionDetail(SessionOut):
    turns: list[TurnOut]
    pending: PendingApproval | None


class ChatIn(_In):
    session_id: Annotated[str, Field(min_length=1, max_length=64)]
    message: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=4000)]


class DecisionIn(_In):
    session_id: Annotated[str, Field(min_length=1, max_length=64)]
    approved: Annotated[bool, Field(strict=True)]        # "ok" or 1 never confirm an order


class OrderEvent(BaseModel):
    from_status: str | None
    to_status: str
    actor: str
    at: str


class OrderOut(BaseModel):
    ticket_id: str
    client_id: str
    ticker: str
    qty: float
    side: str
    type: str
    est_price: float | None
    est_amount: float | None
    status: str
    alpaca_order_id: str | None
    created_at: str
    expires_at: str
    error: str | None


class OrderDetail(OrderOut):
    checks: list[dict[str, Any]]
    events: list[OrderEvent]


class ToolCallOut(BaseModel):
    tool: str
    args: Any
    result: str | None
    truncated: bool
    ms: float | None
    error: str | None
    ts: str


class TraceOut(TurnOut):
    session_id: str
    client_id: str | None
    model: str | None
    input_tokens: int | None
    output_tokens: int | None
    ms: float | None
    usd_estimate: float | None
    tools: list[ToolCallOut]


class SearchIn(_In):
    query: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=500)]
    ticker: Ticker | None = None


class FragmentOut(BaseModel):
    cite: str
    doc_id: str
    title: str
    section: str
    page: int | None
    period_end: str | None
    url: str | None
    text: str


class SearchOut(BaseModel):
    abstain: bool
    degraded: bool
    fragments: list[FragmentOut]


# ------------------------------------------------------------------------------------------- clients
class ProfileIn(_In):
    score: Annotated[int, Field(ge=10, le=50)]
    questionnaire_date: date
    no_loss_tolerance: bool = False


class SituationIn(_In):
    alias: Text80
    age: Annotated[int, Field(ge=18, le=120)]
    experience: Literal["ninguna", "basica", "intermedia", "avanzada"]
    income_source: Literal["salario", "independiente", "pension", "rentas"]
    emergency_fund: bool
    horizon_years: Annotated[float, Field(gt=0, le=80, allow_inf_nan=False)]


class PositionIn(_In):
    ticker: Ticker
    qty: Annotated[float, Field(gt=0, le=1e7, allow_inf_nan=False)]
    avg_cost: Annotated[float, Field(gt=0, le=1e6, allow_inf_nan=False)]


class _Portfolio(_In):
    cash_usd: Money
    positions: Annotated[list[PositionIn], Field(max_length=100)] = []


class PortfolioIn(_Portfolio):
    version: str                         # ClientDetail.portfolio_version the edit started from


class ClientIn(SituationIn, _Portfolio):
    profile: ProfileIn


class ProfileOut(BaseModel):
    profile: ProfileName
    score: int
    questionnaire_date: str
    version: int
    expires: str
    current: bool                        # by the policy engine's rule, not by this layer


class PositionOut(BaseModel):
    ticker: str
    qty: float
    avg_cost: float
    cost_usd: float


class ClientOut(BaseModel):
    client_id: str
    alias: str
    age: int
    experience: str
    income_source: str
    emergency_fund: bool
    horizon_years: float
    profile: ProfileOut | None
    cash_usd: float
    cost_total_usd: float                # cash + positions at average cost: no market price involved


class ClientDetail(ClientOut):
    positions: list[PositionOut]
    portfolio_version: str
    profiles: list[ProfileOut]
    orders: list[OrderOut]


# ------------------------------------------------------------------------------------------- companies
class CompanyIn(_In):
    sector: Text80
    industry: Text80
    risk_level: Annotated[int, Field(ge=1, le=5)]
    risk_basis: Text400


class CompanyDetail(BaseModel):
    company: Company
    ficha: Ficha | None                  # None without knowledge.db
    risks: list[RiskFactor]
