"""Builders for advisor tests: a seeded ops.db with a fake clock, the fake Alpaca, the offline knowledge base and a
scripted LLM. Everything the agent touches is local, so the tests check the code's guarantees, not the model."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from advisor.agent import Advisor
from advisor.market import MarketGateway
from advisor.sim.fake_alpaca import FakeAlpaca
from advisor.sim.offline import OfflineRepo, OfflineRetriever
from advisor.sim.scripted import ScriptedChatClient
from knowledge.ops import OpsStore, seed_clients

T0 = datetime(2026, 12, 18, 15, 0, tzinfo=UTC)     # a Friday, 10:00 in New York


class FakeClock:
    def __init__(self, now: datetime = T0):
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **kw: float) -> None:
        self.now += timedelta(**kw)


def make_store(tmp_path, clock: FakeClock | None = None) -> OpsStore:
    store = OpsStore(tmp_path / "ops.db", clock=clock or FakeClock())
    seed_clients(store)
    return store


def make_advisor(store: OpsStore, steps=(), *, alpaca: FakeAlpaca | None = None, order_mode: str = "live_paper",
                 retriever=None, market_tools=None, **kw) -> tuple[Advisor, ScriptedChatClient, FakeAlpaca]:
    alpaca = alpaca or FakeAlpaca(today=store.now().date())
    llm = ScriptedChatClient(steps)
    gateway = MarketGateway(alpaca.call, clock=store.clock)
    adv = Advisor(chat_client=llm, store=store, repo=OfflineRepo(), retriever=retriever or OfflineRetriever(),
                  gateway=gateway, market_tools=alpaca.tools() if market_tools is None else market_tools,
                  order_mode=order_mode, usd_per_mtok={"input": 3.0, "output": 15.0}, **kw)
    return adv, llm, alpaca


def alpaca_orders(alpaca: FakeAlpaca) -> list[dict]:
    return [a for n, a in alpaca.calls if n == "place_stock_order"]
