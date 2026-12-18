"""T3 spike: prove MAF + Alpaca MCP end to end on this machine, before anything else depends on it.

  1. list the tools the model can see (must be exactly ALPACA_ALLOWLIST);
  2. ask for the market clock and an AAPL quote (no approval needed);
  3. ask to buy 1 AAPL: MAF must pause with an approval request; we REJECT it and check no order exists;
  4. ask again and APPROVE it; the agent reports the order id/status (filled in market hours, else accepted).

Needs in .env: ALPACA_API_KEY, ALPACA_SECRET_KEY (paper), OPENAI_API_KEY, OPENAI_CHAT_MODEL.
Run:  uv run python scripts/spike_alpaca.py            (add --no-order to stop after step 2)
"""
from __future__ import annotations

import asyncio
import sys

from agent_framework import Agent, Message
from agent_framework.openai import OpenAIChatClient

from advisor.mcp_alpaca import ALPACA_ALLOWLIST, make_alpaca_tool
from common.settings import get_settings

INSTRUCTIONS = ("Eres un agente de prueba técnica. Usa las herramientas de Alpaca para responder. "
                "Para comprar usa place_stock_order con side=buy, type=market, time_in_force=day. "
                "Responde en español.")


async def _ask(agent: Agent, session, prompt: str):
    print(f"\n>>> {prompt}")
    result = await agent.run(prompt, session=session)
    print(f"<<< {result.text}")
    return result


async def _answer(agent: Agent, session, result, approve: bool):
    for req in result.user_input_requests:
        if req.function_call is None:
            continue
        print(f"    approval requested: {req.function_call.name} {req.function_call.arguments} -> "
              f"{'APPROVE' if approve else 'REJECT'}")
        result = await agent.run(Message("user", [req.to_function_approval_response(approve)]), session=session)
        print(f"<<< {result.text}")
    return result


async def main(place_order: bool) -> None:
    s = get_settings()
    client = OpenAIChatClient(model=s.require("openai_chat_model"), api_key=s.require("openai_api_key"))
    async with make_alpaca_tool(s) as alpaca:
        visible = sorted(f.name for f in alpaca.functions)
        print("visible tools:", visible)
        assert set(visible) == set(ALPACA_ALLOWLIST), f"allowlist mismatch: {set(visible) ^ set(ALPACA_ALLOWLIST)}"

        agent = Agent(client=client, name="spike", instructions=INSTRUCTIONS, tools=[alpaca])
        session = agent.create_session()
        await _ask(agent, session, "¿Está abierto el mercado de EE. UU. ahora? Dame el último precio de AAPL.")
        if not place_order:
            return

        r = await _ask(agent, session, "Compra 1 acción de AAPL a mercado.")
        assert r.user_input_requests, "place_stock_order must pause for approval"
        await _answer(agent, session, r, approve=False)
        await _ask(agent, session, "Lista mis órdenes de hoy, si hay alguna.")

        r = await _ask(agent, session, "Ahora sí: compra 1 acción de AAPL a mercado.")
        assert r.user_input_requests, "place_stock_order must pause for approval"
        await _answer(agent, session, r, approve=True)
        await _ask(agent, session, "Consulta el estado de esa orden con get_order_by_id y dame id y estado.")


if __name__ == "__main__":
    asyncio.run(main(place_order="--no-order" not in sys.argv[1:]))
