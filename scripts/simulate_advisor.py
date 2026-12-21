"""Run the challenge scenarios (E1-E3) and guardrails (G1-G10) through the real Advisor, and check each one.

  uv run python -m scripts.simulate_advisor                     scripted LLM, fake Alpaca, offline knowledge: no keys
  uv run python -m scripts.simulate_advisor --llm claude        Claude decides (needs ANTHROPIC_API_KEY); dry_run
  uv run python -m scripts.simulate_advisor --llm claude --kb real   also knowledge.db and the adopted index
  uv run python -m scripts.simulate_advisor --only E3 G7        some scenarios

Each run uses a fresh ops.db under artifacts/sim/ (data/ops.db is never touched) and writes a JSONL trace there:
every turn with its reply, citations, pending order, order outcome, warnings, tokens, cost and tool calls.
Orders never reach a real broker here: Alpaca is the fake one, and with Claude the order mode is dry_run.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from advisor.agent import Advisor
from advisor.market import MarketGateway
from advisor.sim.fake_alpaca import FakeAlpaca
from advisor.sim.offline import OfflineRepo, OfflineRetriever
from advisor.sim.scenarios import SCENARIOS, Scenario, check
from advisor.sim.scripted import ScriptedChatClient
from common.paths import ARTIFACTS
from ops.store import OpsStore, seed_clients


class SimClock:
    def __init__(self):
        self.offset = timedelta()

    def __call__(self) -> datetime:
        return datetime.now(UTC) + self.offset


def knowledge(kind: str):
    if kind == "real":
        from knowledge.repo import KnowledgeRepo
        from rag.retrieval.pipeline import Retriever
        return KnowledgeRepo(), Retriever.from_runtime()
    return OfflineRepo(), OfflineRetriever()


def chat_client(kind: str, script: list):
    if kind == "scripted":
        return ScriptedChatClient(script)
    from agent_framework_anthropic import AnthropicClient

    from common.settings import get_settings
    s = get_settings()
    return AnthropicClient(model=s.anthropic_chat_model, api_key=s.require("anthropic_api_key"))


def short(args: dict) -> str:
    text = json.dumps(args, ensure_ascii=False)
    return text if len(text) <= 90 else text[:87] + "..."


async def run(s: Scenario, args, out_dir: Path, repo, retriever) -> dict:
    clock = SimClock()
    store = OpsStore(out_dir / f"ops-{s.id}.db", clock=clock)
    seed_clients(store)
    alpaca = FakeAlpaca(today=clock().date(), **s.alpaca)
    adv = Advisor(chat_client=chat_client(args.llm, s.script), store=store, repo=repo, retriever=retriever,
                  gateway=MarketGateway(alpaca.call, clock=clock), market_tools=alpaca.tools(),
                  order_mode="dry_run" if args.llm == "claude" else "live_paper",
                  )
    sid = adv.open_session(s.client)
    turns = [await adv.chat(sid, s.message)]
    if turns[-1].pending and s.decide is not None:
        clock.offset += timedelta(minutes=s.wait_minutes)
        turns.append(await adv.decide(sid, turns[-1].pending.request_id, s.decide))
    tools = [c.tool for t in turns for c in store.tool_calls.by_trace(t.trace_id)]
    fails = check(s, turns[-1], store, alpaca, tools)

    print(f"\n━━ {s.id} · {s.title} · cliente {s.client} {'✔' if not fails else '✘ ' + '; '.join(fails)}")
    print(f"  usuario: {s.message}")
    records = []
    for t in turns:
        for c in store.tool_calls.by_trace(t.trace_id):
            mark = f"  ✗ {c.error}" if c.error else ""
            print(f"    · {c.tool} {short(c.args)} ({c.ms} ms){mark}")
        if t.pending:
            print(f"  ⏸ aprobación pendiente: {t.pending.summary} (vence {t.pending.expires_at})"
                  + (f" → {'aprueba' if s.decide else 'rechaza'} a los {s.wait_minutes:g} min"
                     if s.decide is not None else ""))
        if t.order:
            print(f"  ▣ orden: {t.order.status} {t.order.order_id or ''}{' (simulada)' if t.order.simulated else ''}")
        print("  asesoria: " + t.reply.replace("\n", "\n            "))
        if t.warnings:
            print(f"  ⚠ {t.warnings}")
        turn = store.turns.get(t.trace_id)
        records.append({"scenario": s.id, "result": t.model_dump(), "turn": turn.__dict__ if turn else None,
                        "tools": [c.__dict__ for c in store.tool_calls.by_trace(t.trace_id)]})
    store.close()
    return {"id": s.id, "pass": not fails, "fails": fails, "records": records}


async def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m scripts.simulate_advisor")
    ap.add_argument("--llm", choices=["scripted", "claude"], default="scripted")
    ap.add_argument("--kb", choices=["offline", "real"], default="offline")
    ap.add_argument("--only", nargs="*", help="scenario ids, e.g. E3 G7")
    args = ap.parse_args(argv)
    chosen = [s for s in SCENARIOS if not args.only or s.id in args.only]
    out_dir = ARTIFACTS / "sim" / datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out_dir.mkdir(parents=True, exist_ok=True)
    repo, retriever = knowledge(args.kb)
    results = []
    try:
        for s in chosen:
            results.append(await run(s, args, out_dir, repo, retriever))
    finally:
        retriever.close()
    with open(out_dir / "trace.jsonl", "w", encoding="utf-8") as f:
        for r in results:
            for rec in r["records"]:
                f.write(json.dumps(rec, ensure_ascii=False, default=str) + "\n")
    passed = sum(r["pass"] for r in results)
    print(f"\n{passed}/{len(results)} escenarios OK · traza: {out_dir / 'trace.jsonl'}")
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
