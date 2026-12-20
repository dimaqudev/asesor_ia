"""Chat with the advisor in the terminal: the real agent (Claude + tools + policy engine + order flow).

  uv run python -m scripts.chat                          cliente C002, Alpaca falso, órdenes dry_run
  uv run python -m scripts.chat --cliente C003 --mercado alpaca     Alpaca paper real (claves en .env)
  uv run python -m scripts.chat --ordenes live_paper --mercado alpaca   órdenes reales en paper trading
  uv run python -m scripts.chat --sesion <id>            retoma una sesión

Commands: /clientes · /cliente C003 (new session) · /traza (tools of the last turn) · /sesion · /salir
An order is confirmed only with s/n at the prompt it shows, never by chatting. Each turn is traced to LangSmith when
LANGSMITH_API_KEY is set (full contents with ENABLE_SENSITIVE_DATA=true); the trace id is printed after the reply.
The chat uses its own ops.db (artifacts/chat/ops.db) unless --db says otherwise, so data/ops.db is not touched.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path

from advisor.agent import Advisor, AdvisorError, TurnResult, open_advisor
from common import tracing
from common.paths import ARTIFACTS, DATA, INDEXES
from common.settings import get_settings
from knowledge.ops import OpsStore, UnknownClient, from_iso, seed_clients

DIM, BOLD, RED, GREEN, YELLOW, CYAN, RESET = "\033[2m", "\033[1m", "\033[31m", "\033[32m", "\033[33m", "\033[36m", \
    "\033[0m"


def color(text: str, c: str) -> str:
    return f"{c}{text}{RESET}" if sys.stdout.isatty() else text


def describe(c) -> str:
    d = c.model_dump()
    if c.id.startswith("S"):
        period = f" ({d['period_end']})" if d.get("period_end") else ""
        return f"{d.get('title')} › {d.get('section') or ''}{period}"
    if c.id.startswith("F"):
        return " ".join(str(d[k]) for k in ("form", "fiscal_year", "fiscal_period", "concept", "accession")
                        if d.get(k))
    if c.id.startswith("M"):
        return (f"{d.get('ticker')} {d.get('price', '')} ({d.get('source', d.get('tool', ''))}, "
                f"{d.get('as_of') or d.get('to') or ''})")
    return f"{d.get('label')}: “{(d.get('quote') or '')[:90]}”"


def show(r: TurnResult, project: str | None) -> None:
    print(f"\n{color('asesoria', BOLD)}: {r.reply}")
    if r.citations:
        print(color("  fuentes:", DIM))
        for c in r.citations:
            print(color(f"   [{c.id}] {describe(c)}", DIM))
    if r.order:
        o = r.order
        tag = GREEN if o.status in ("filled", "accepted") else RED
        extra = " (simulada)" if o.simulated else " (estado incierto)" if o.uncertain else ""
        print(color(f"  ▣ orden {o.status}{extra} · ticket {o.ticket_id[:8]} · id {o.order_id or '-'}"
                    + (f" · precio {o.filled_avg_price}" if o.filled_avg_price else "")
                    + (f" · {o.error}" if o.error else ""), tag))
    if r.degraded:
        print(color(f"  ⚠ degradado: {', '.join(r.degraded)}", YELLOW))
    if r.warnings:
        print(color(f"  ⚠ {'; '.join(r.warnings)}", YELLOW))
    trace = f" · LangSmith ({project}) trace {r.otel_trace_id}" if project and r.otel_trace_id else ""
    print(color(f"  {r.kind} · traza {r.trace_id}{trace}", DIM))


async def ask(prompt: str) -> str:
    try:
        return (await asyncio.to_thread(input, prompt)).strip()
    except EOFError:
        return "/salir"


async def confirm(adv: Advisor, sid: str, r: TurnResult, project: str | None) -> TurnResult:
    """Show the order card and get an explicit s/n. Nothing else confirms."""
    while r.pending:
        p = r.pending
        left = int((from_iso(p.expires_at) - adv.store.now()).total_seconds())
        print(color(f"\n  ┌ ORDEN POR CONFIRMAR: {p.summary}", CYAN))
        for c in p.checks:
            mark = {"pass": "✔", "warn": "!", "fail": "✘", "review": "?"}.get(c["status"], "·")
            print(color(f"  │ {mark} {c['rule_id']}: {c['detail']}", CYAN))
        left = max(left, 0)
        print(color(f"  └ vence en {left // 60}:{left % 60:02d} (5 minutos desde que se preparó)", CYAN))
        answer = ""
        while answer not in ("s", "n"):
            answer = (await ask(color("  ¿Confirmar la compra? [s/n] ", BOLD))).lower()[:1]
        r = await adv.decide(sid, p.request_id, answer == "s")
        tracing.flush()
        show(r, project)
    return r


def pick_kb(choice: str) -> str:
    if choice != "auto":
        return choice
    try:
        from retrieval.pipeline import load_runtime
        built = (DATA / "knowledge.db").exists() and (INDEXES / str(load_runtime().get("index_id"))).exists()
    except Exception:  # noqa: BLE001
        built = False
    return "real" if built else "offline"


async def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m scripts.chat", description="Chat con el agente AsesorIA.")
    ap.add_argument("--cliente", default="C002")
    ap.add_argument("--sesion", help="retoma una sesión existente")
    ap.add_argument("--mercado", choices=["fake", "alpaca"], default="fake")
    ap.add_argument("--kb", choices=["auto", "real", "offline"], default="auto")
    ap.add_argument("--ordenes", choices=["dry_run", "live_paper"], default="dry_run")
    ap.add_argument("--db", type=Path, default=ARTIFACTS / "chat" / "ops.db")
    ap.add_argument("-v", "--verbose", action="store_true", help="logs del framework en la terminal")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO if args.verbose else logging.ERROR,
                        format="%(levelname)s %(name)s: %(message)s")

    s = get_settings()
    project = tracing.setup_langsmith(s)
    kb = pick_kb(args.kb)
    store = OpsStore(args.db)
    seed_clients(store)
    print(color("AsesorIA · chat de prueba", BOLD))
    print(color(f"  modelo {s.anthropic_chat_model} · mercado {args.mercado} · base {kb} · órdenes {args.ordenes} · "
                f"ops.db {args.db}", DIM))
    print(color(f"  LangSmith: {'proyecto ' + project if project else 'apagado (sin clave o TRACING=false)'}"
                + (f" · contenido {'completo' if tracing.content_enabled() else 'solo metadatos y errores'}"
                   if project else ""), DIM))
    if kb == "offline":
        print(color("  base offline: solo catálogo y políticas; para 10-K y cifras construye knowledge.db y el "
                    "índice", YELLOW))
    try:
        async with open_advisor(s, store, market=args.mercado, kb=kb, order_mode=args.ordenes) as adv:
            sid = args.sesion or adv.open_session(args.cliente)
            print(color(f"  cliente {adv.client_of(sid)} · sesión {sid} · /salir para terminar\n", DIM))
            last: TurnResult | None = None
            while True:
                msg = await ask(color("tú: ", BOLD))
                if not msg:
                    continue
                if msg in ("/salir", "/exit", "/q"):
                    break
                if msg == "/clientes":
                    for c in store.clients.all():
                        prof = store.clients.profile(c.client_id)
                        print(f"  {c.client_id} · {c.alias} · {prof.profile if prof else 'sin perfil'}")
                    continue
                if msg.startswith("/cliente"):
                    try:
                        sid = adv.open_session(msg.split()[1].upper())
                        print(color(f"  nueva sesión {sid} con {adv.client_of(sid)}", DIM))
                    except (IndexError, UnknownClient):
                        print(color("  uso: /cliente C003 (ver /clientes)", YELLOW))
                    continue
                if msg == "/sesion":
                    print(f"  sesión {sid} · cliente {adv.client_of(sid)}")
                    continue
                if msg == "/traza":
                    if last:
                        for c in store.tool_calls.by_trace(last.trace_id):
                            out = (c.result_json or "")[:160]
                            print(color(f"  · {c.tool} {json.dumps(c.args, ensure_ascii=False)[:100]} "
                                        f"({c.ms} ms){' ✗ ' + c.error if c.error else ''}\n      → {out}", DIM))
                    continue
                print(color("  pensando…", DIM), end="\r")
                try:
                    last = await adv.chat(sid, msg)
                except AdvisorError as e:
                    print(color(f"  {e}", YELLOW))
                    continue
                tracing.flush()
                show(last, project)
                last = await confirm(adv, sid, last, project)
    finally:
        tracing.flush()
        store.close()
    print(color(f"hasta luego · {datetime.now(UTC):%H:%M} UTC", DIM))
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
