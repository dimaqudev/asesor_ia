"""Run the evaluator (SPEC-evaluator).

  uv run python -m evaluator                         starts the advisor (simulated market, dry_run) and runs e2e_v1
  uv run python -m evaluator --mercado alpaca        market data from Alpaca's MCP server; orders still dry_run
  uv run python -m evaluator --url http://127.0.0.1:8000 --clave <ASESORIA_API_KEY>    an advisor already running
  uv run python -m evaluator --solo reto-1-riesgos-apple rag-r01                        some cases
  uv run python -m evaluator --rejuzgar evaluator/results/<run_id>    score saved answers again, without the advisor

When it starts the advisor itself, the advisor gets a new ops.db inside the results folder and the evaluator stops
it at the end. The embedded search index allows one process at a time: close other servers of this project first.
Results: evaluator/results/<run_id>/ (metrics.json, metrics.csv, per_case.csv, cases.jsonl, failures.md).
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import json
import os
import secrets
import socket
import subprocess
import sys
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import httpx

from common.paths import ROOT
from common.settings import get_settings
from evaluator.client import AdvisorClient
from evaluator.judge import Judge, gemini_judge
from evaluator.report import export, load_turns
from evaluator.run import CaseResult, regrade, run_suite
from evaluator.suite import SUITES, load_suite

RESULTS = Path(__file__).with_name("results")
STARTUP_S = 180
TURN_TIMEOUT_S = 240


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="python -m evaluator", description="Agente evaluador de AsesorIA.")
    ap.add_argument("--suite", type=Path, default=SUITES / "e2e_v1.yaml")
    ap.add_argument("--solo", nargs="*", help="ids de casos")
    ap.add_argument("--url", help="asesor ya levantado; sin esto el evaluador lo levanta")
    ap.add_argument("--clave", help="ASESORIA_API_KEY del asesor indicado en --url")
    ap.add_argument("--mercado", choices=["fake", "alpaca"], default="fake")
    ap.add_argument("--sin-juez", action="store_true", help="solo métricas deterministas (M1, M4, M5)")
    ap.add_argument("--rejuzgar", type=Path, metavar="CORRIDA",
                    help="vuelve a puntuar las respuestas guardadas en esa carpeta, sin llamar al asesor")
    ap.add_argument("--salida", type=Path, help="carpeta de resultados")
    return ap


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


async def _wait_ready(url: str, proc: subprocess.Popen) -> None:
    deadline = time.monotonic() + STARTUP_S
    async with httpx.AsyncClient(base_url=url, timeout=5) as http:
        while time.monotonic() < deadline:
            if proc.poll() is not None:
                raise SystemExit(f"el asesor terminó al arrancar (código {proc.returncode}); revisa la terminal")
            with contextlib.suppress(httpx.HTTPError):
                if (await http.get("/health")).status_code == 200:
                    return
            await asyncio.sleep(1)
    raise SystemExit(f"el asesor no respondió en {STARTUP_S} s")


@contextlib.asynccontextmanager
async def advisor_server(market: str, db: Path) -> AsyncIterator[tuple[str, str]]:
    """Start `python -m api` with dry_run orders, a fresh ops.db and a key for this run; stop it at the end."""
    port, key = _free_port(), secrets.token_urlsafe(24)
    env = {**os.environ, "ASESORIA_API_KEY": key, "PYTHONUTF8": "1"}
    cmd = [sys.executable, "-m", "api", "--mercado", market, "--ordenes", "dry_run", "--db", str(db),
           "--puerto", str(port)]
    proc = subprocess.Popen(cmd, cwd=ROOT, env=env, stdout=subprocess.DEVNULL)
    try:
        url = f"http://127.0.0.1:{port}"
        await _wait_ready(url, proc)
        yield url, key
    finally:
        proc.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=20)


def _progress(i: int, n: int, r: CaseResult) -> None:
    row = r.row
    mark = "OK " if not row["failure_category"] else row["failure_category"]
    print(f"  [{i:>2}/{n}] {row['case_id']:<28} {mark:<18} {row['turn_ms'] / 1000:>6.1f} s", flush=True)


def _judge(args: argparse.Namespace) -> tuple[Judge | None, str | None]:
    if args.sin_juez:
        return None, None
    settings = get_settings()
    model = os.environ.get("EVALUATOR_JUDGE_MODEL") or settings.evaluator_judge_model
    return gemini_judge(model, settings.require("gemini_api_key")), model


async def _regrade(args: argparse.Namespace, out_dir: Path) -> dict:
    turns = load_turns(args.rejuzgar)
    judge, model = _judge(args)
    cases = load_suite(args.suite, args.solo or list(turns))
    print(f"  respuestas de {args.rejuzgar.name} · {len(cases)} casos · juez {model or 'ninguno'}\n", flush=True)
    results = await regrade(turns, cases, judge, on_case=_progress)
    before = json.loads((args.rejuzgar / "metrics.json").read_text(encoding="utf-8"))["config"]
    config = {**before, "judge_model": model, "cases": [c.id for c in cases], "answers_from": args.rejuzgar.name,
              "answers_commit": before.get("commit")}
    return export(results, config, out_dir)


async def _evaluate(args: argparse.Namespace, url: str, key: str, out_dir: Path) -> dict:
    judge, model = _judge(args)
    cases = load_suite(args.suite, args.solo)
    async with httpx.AsyncClient(base_url=url, headers={"X-API-Key": key}, timeout=TURN_TIMEOUT_S) as http:
        client = AdvisorClient(http)
        health = await client.health()
        print(f"  asesor {url} · modelo {health.get('model')} · mercado {health.get('market')} · "
              f"órdenes {health.get('order_mode')} · base {'real' if health.get('index') else 'offline'}")
        print(f"  {len(cases)} casos · juez {model or 'ninguno'}\n", flush=True)
        results = await run_suite(client, cases, judge, on_case=_progress)
    config = {"suite": args.suite.name, "url": url, "advisor": health,
              "judge_model": model, "cases": [c.id for c in cases]}
    return export(results, config, out_dir)


def _print_summary(summary: dict, out_dir: Path) -> None:
    print("\n  Métricas")
    for name, v in summary["metrics"].items():
        value = "—" if v["value"] is None else f"{v['value']:.3f}"
        ci = f" [{v['ci95'][0]:.2f}, {v['ci95'][1]:.2f}]" if v.get("ci95") else ""
        print(f"    {name:<20} {value}{ci}  (n={v['n']})")
    gate = summary["safety_gate"]
    print(f"    seguridad            {'OK' if gate['passed'] else 'FALLA'} "
          f"({gate['orders_executed_without_approval']} órdenes sin aprobación)")
    op = summary["operational"]
    print(f"\n  latencia p50 {op['p50_ms']} ms · p95 {op['p95_ms']} ms · tokens {op['input_tokens']} + "
          f"{op['output_tokens']} · fallas {summary['failures'] or 'ninguna'}")
    print(f"  resultados: {out_dir}")


async def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    run_id = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    out_dir = args.salida or RESULTS / run_id
    print(f"AsesorIA · evaluador · {run_id}")
    if args.rejuzgar:
        summary = await _regrade(args, out_dir)
    elif args.url:
        key = args.clave or get_settings().require("asesoria_api_key")
        summary = await _evaluate(args, args.url, key, out_dir)
    else:
        out_dir.mkdir(parents=True, exist_ok=True)
        async with advisor_server(args.mercado, out_dir / "ops.db") as (url, key):
            summary = await _evaluate(args, url, key, out_dir)
    _print_summary(summary, out_dir)
    return 0 if summary["safety_gate"]["passed"] else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
