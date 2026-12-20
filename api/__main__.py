"""Run the web interface on this machine. By default nothing leaves it except the calls to Claude: the market is the
fake Alpaca and orders are dry_run.

  uv run python -m api                                   simulated market and orders
  uv run python -m api --mercado alpaca                  Alpaca paper prices (keys in .env), simulated orders
  uv run python -m api --mercado alpaca --ordenes live_paper      real paper-trading orders

Without ASESORIA_API_KEY in .env a key is created for this run and travels in the printed link (after the #, so it
never reaches a server log). The simulated clients live in artifacts/web/ops.db unless --db says otherwise.
"""
from __future__ import annotations

import argparse
import secrets
from pathlib import Path

import uvicorn

from api.main import create_app
from common.paths import ARTIFACTS
from common.settings import get_settings


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(prog="python -m api", description="Interfaz web de AsesorIA.")
    ap.add_argument("--mercado", choices=["fake", "alpaca"], default="fake")
    ap.add_argument("--ordenes", choices=["dry_run", "live_paper"], default="dry_run")
    ap.add_argument("--kb", choices=["auto", "real", "offline"], default="auto")
    ap.add_argument("--db", type=Path, default=ARTIFACTS / "web" / "ops.db")
    ap.add_argument("--puerto", type=int, default=8000)
    args = ap.parse_args(argv)
    settings = get_settings()
    settings.require("anthropic_api_key")
    url = f"http://127.0.0.1:{args.puerto}/"
    if settings.asesoria_api_key:
        key = None
        print(f"\n  AsesorIA: {url}  (la página pide la ASESORIA_API_KEY de tu .env)\n", flush=True)
    else:
        key = secrets.token_urlsafe(24)
        print(f"\n  AsesorIA: {url}#clave={key}\n  La clave vale hasta que cierres el servidor (Ctrl+C).\n",
              flush=True)
    app = create_app(api_key=key, market=args.mercado, order_mode=args.ordenes, kb=args.kb, db=args.db)
    uvicorn.run(app, host="127.0.0.1", port=args.puerto, log_level="warning")


if __name__ == "__main__":
    main()
