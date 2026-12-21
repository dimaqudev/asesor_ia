"""Record the challenge's three scenarios on the web page and save the evidence (docs/evidencia/).

  uv run --with playwright python -m scripts.record_demo                       simulated orders (dry_run)
  uv run --with playwright python -m scripts.record_demo --ordenes live_paper  buys 5 MSFT on the Alpaca paper account
  uv run python -m scripts.record_demo --estado                                asks Alpaca again about the saved order

It starts its own advisor (Alpaca market data, its own ops.db) and stops it at the end. The first time, install the
browser with `uv run --with playwright playwright install chromium`. The embedded search index allows one process at a
time: close other servers of this project first, or point ASESORIA_ARTIFACTS_DIR to a copy of artifacts/.

Writes video.webm, one screenshot per step, escenarios.json (question, answer, citations and tools of each turn; tool
results are left out because they carry account data) and orden.json (the order as Alpaca reports it). The published
demo.mp4 is video.webm converted with ffmpeg: `ffmpeg -i video.webm -c:v libx264 -crf 26 -pix_fmt yuv420p demo.mp4`.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from advisor.market import payload
from advisor.mcp_alpaca import make_alpaca_tool
from common.paths import ARTIFACTS, ROOT

OUT = ROOT / "docs" / "evidencia"
PORT = 8124
SIZE = {"width": 1280, "height": 800}
TURN_MS = 150_000
SCENARIOS = [
    ("1-riesgos-apple", "Escenario 1 · RAG con citas", "¿Qué riesgos menciona Apple en su último reporte anual?"),
    ("2-oportunidades", "Escenario 2 · RAG, mercado por MCP y perfil del cliente",
     "Tengo un perfil moderado y USD 10,000. ¿Qué oportunidades ves entre MSFT, NVDA y un ETF de bonos?"),
    ("3-orden", "Escenario 3 · Orden con confirmación humana", "Compra 5 acciones de MSFT."),
]
ORDER_FIELDS = ("id", "client_order_id", "symbol", "side", "qty", "type", "time_in_force", "status", "submitted_at",
                "filled_at", "filled_qty", "filled_avg_price")
CAPTION = """text => {
  const el = document.getElementById('demo-caption') ?? document.body.appendChild(document.createElement('div'));
  el.id = 'demo-caption'; el.textContent = text;
  Object.assign(el.style, {position: 'fixed', top: '10px', left: '50%', transform: 'translateX(-50%)', zIndex: 99,
    background: '#00463c', color: '#fff', padding: '8px 16px', borderRadius: '6px', font: '600 15px system-ui'});
}"""
SCROLL = "([sel, y]) => { document.querySelector(sel).scrollTop = y; }"


async def order_status(order_id: str) -> dict:
    """The order as Alpaca's MCP server reports it, without account data."""
    async with make_alpaca_tool() as alpaca:
        data = payload(await alpaca.call_tool("get_order_by_id", order_id=order_id))
    return {k: data.get(k) for k in ORDER_FIELDS}


def _wait_ready(http: httpx.Client, proc: subprocess.Popen) -> dict:
    for _ in range(120):
        if proc.poll() is not None:
            raise SystemExit("el asesor terminó al arrancar; revisa la terminal")
        try:
            return http.get("/health").raise_for_status().json()
        except httpx.HTTPError:
            time.sleep(1)
    raise SystemExit("el asesor no respondió")


def _read_slowly(page: Any) -> None:
    """Scroll the last answer from its start to its end."""
    top, end = page.evaluate("""() => {
      const log = document.querySelector('.log'), r = [...log.querySelectorAll('.reply')].at(-1);
      return [r.offsetTop - log.offsetTop, log.scrollHeight - log.clientHeight]; }""")
    y = min(top, end)
    while y < end:
        page.evaluate(SCROLL, [".log", y])
        page.wait_for_timeout(900)
        y += 260
    page.evaluate(SCROLL, [".log", end])
    page.wait_for_timeout(1500)


def _ask(page: Any, caption: str, question: str) -> None:
    page.get_by_role("button", name="Nueva conversación").click()
    page.evaluate(CAPTION, caption)
    page.wait_for_timeout(1200)
    page.locator("#message").press_sequentially(question, delay=25)
    page.wait_for_timeout(500)
    page.keyboard.press("Enter")
    page.locator(".reply").last.wait_for(timeout=TURN_MS)


def _play(page: Any, out: Path) -> list[str]:
    """The three scenarios -> their session ids."""
    sessions = []
    for name, caption, question in SCENARIOS:
        _ask(page, caption, question)
        if name == "3-orden":
            page.locator("section.order").wait_for(timeout=5000)
            page.locator("section.order summary").click()
            page.locator("section.order .actions").scroll_into_view_if_needed()
            page.wait_for_timeout(3000)
            page.screenshot(path=out / "3-orden-por-confirmar.png")
            page.get_by_role("button", name="Confirmar compra").click()
            page.locator("div.order.done").wait_for(timeout=TURN_MS)
            page.wait_for_timeout(1500)
            page.screenshot(path=out / "3-orden-confirmada.png")
        else:
            page.screenshot(path=out / f"{name}.png")
        if name == "1-riesgos-apple":
            page.get_by_text("Cómo llegó a la respuesta").last.click()
        _read_slowly(page)
        sessions.append(page.url.rsplit("/", 1)[-1])
    return sessions


def _record(url: str, key: str, out: Path) -> list[str]:
    from playwright.sync_api import sync_playwright  # pyright: ignore[reportMissingImports]

    with sync_playwright() as p:
        browser = p.chromium.launch()
        ctx = browser.new_context(viewport=SIZE, record_video_dir=str(out / "tmp"), record_video_size=SIZE,
                                  locale="es-PE")
        page = ctx.new_page()
        try:
            page.goto(f"{url}/#clave={key}")
            page.locator("#message").wait_for()
            return _play(page, out)
        finally:
            ctx.close()
            page.video.save_as(out / "video.webm")
            browser.close()
            shutil.rmtree(out / "tmp", ignore_errors=True)


def _turns(http: httpx.Client, session_id: str) -> list[dict]:
    turns = []
    for t in http.get(f"/v1/sessions/{session_id}").raise_for_status().json()["turns"]:
        trace = http.get(f"/v1/traces/{t['trace_id']}").raise_for_status().json()
        turns.append({"message": t["message"], "kind": t["kind"], "reply": t["reply"], "citations": t["citations"],
                      "warnings": t["warnings"], "trace_id": t["trace_id"], "ts": t["ts"], "model": trace["model"],
                      "ms": trace["ms"], "input_tokens": trace["input_tokens"],
                      "output_tokens": trace["output_tokens"],
                      "tools": [{"tool": c["tool"], "args": c["args"], "ms": c["ms"], "error": c["error"]}
                                for c in trace["tools"]]})
    return turns


def _write(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def record(order_mode: str, out: Path) -> None:
    out.mkdir(parents=True, exist_ok=True)
    key, url = secrets.token_urlsafe(24), f"http://127.0.0.1:{PORT}"
    db = ARTIFACTS / "demo" / f"ops-{int(time.time())}.db"
    db.parent.mkdir(parents=True, exist_ok=True)
    proc = subprocess.Popen([sys.executable, "-m", "api", "--mercado", "alpaca", "--ordenes", order_mode, "--kb",
                             "real", "--db", str(db), "--puerto", str(PORT)], cwd=ROOT, stdout=subprocess.DEVNULL,
                            env={**os.environ, "ASESORIA_API_KEY": key, "PYTHONUTF8": "1"})
    try:
        with httpx.Client(base_url=url, headers={"X-API-Key": key}, timeout=30) as http:
            health = _wait_ready(http, proc)
            print("asesor:", health)
            sessions = _record(url, key, out)
            scenarios = [{"scenario": name, "turns": _turns(http, sid)}
                         for (name, _, _), sid in zip(SCENARIOS, sessions, strict=True)]
            orders = http.get("/v1/clients/C002").raise_for_status().json().get("orders") or []
    finally:
        proc.terminate()
        proc.wait(timeout=20)
    _write(out / "escenarios.json", {"advisor": health, "client_id": "C002", "scenarios": scenarios})
    order_id = next((o["alpaca_order_id"] for o in orders if o.get("alpaca_order_id")), None)
    print("orden:", order_id)
    if order_id and order_mode == "live_paper":
        _write(out / "orden.json", asyncio.run(order_status(order_id)))


def main() -> None:
    ap = argparse.ArgumentParser(prog="python -m scripts.record_demo", description="Graba la demo del reto.")
    ap.add_argument("--ordenes", choices=["dry_run", "live_paper"], default="dry_run")
    ap.add_argument("--salida", type=Path, default=OUT)
    ap.add_argument("--estado", action="store_true", help="solo actualiza orden.json con el estado actual en Alpaca")
    args = ap.parse_args()
    if args.estado:
        saved = json.loads((args.salida / "orden.json").read_text(encoding="utf-8"))
        order = asyncio.run(order_status(saved["id"]))
        _write(args.salida / "orden.json", order)
        print(order)
        return
    record(args.ordenes, args.salida.resolve())


if __name__ == "__main__":
    main()
