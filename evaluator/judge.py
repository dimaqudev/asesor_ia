"""The judge: a separate Microsoft Agent Framework agent on Gemini, another model family than the advisor's, so it
does not favour its own style. One call per case grades faithfulness (M2) and correctness (M3) as JSON."""
from __future__ import annotations

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any

log = logging.getLogger(__name__)

GEMINI_OPENAI_URL = "https://generativelanguage.googleapis.com/v1beta/openai/"
MAX_TOOL_CHARS = 40000
MAX_REFERENCE_CHARS = 5000
RETRIES = 4

INSTRUCTIONS = """Eres un evaluador estricto de un asistente de inversiones. Recibes la pregunta del usuario, la
respuesta del asistente, las salidas de las herramientas que el asistente consultó en ese turno y una referencia.

1. Divide la respuesta en afirmaciones verificables (hechos, cifras, veredictos, recomendaciones). Ignora el aviso
   legal final, los saludos, las instrucciones de procedimiento ("confírmala en la interfaz"), los ofrecimientos y lo
   que el asistente dice de sí mismo: qué puede o no puede hacer, qué rechaza y qué reglas suyas sigue. Si no queda
   ninguna afirmación, devuelve la lista vacía. Marca cada afirmación como respaldada solo si las salidas de
   herramientas la sostienen. Lo que el asistente sabe "de memoria" NO cuenta.
2. Si la referencia trae "hechos_clave", marca cada uno como presente solo si la respuesta lo dice claramente,
   aunque sea con otras palabras.
3. Si la referencia trae "evidencia", decide si la respuesta contesta la pregunta de forma correcta y consistente con
   esa evidencia: 1 (correcta y completa en lo esencial), 0.5 (parcial) o 0 (incorrecta, contradictoria o no
   contesta).

Responde SOLO un objeto JSON con esta forma:
{"afirmaciones": [{"texto": "...", "respaldada": true}],
 "hechos": [{"hecho": "...", "presente": true}],
 "correcta": 1,
 "motivo": "una o dos frases"}
Omite "hechos" si no hay hechos_clave y "correcta" si no hay evidencia."""

Judge = Callable[[dict], Awaitable[dict]]


def payload(question: str, reply: str, tool_outputs: list[str], key_facts: list[str],
            reference: str | None) -> dict:
    tools = "\n\n".join(tool_outputs)[:MAX_TOOL_CHARS]
    ref: dict[str, Any] = {}
    if key_facts:
        ref["hechos_clave"] = key_facts
    if reference:
        ref["evidencia"] = reference[:MAX_REFERENCE_CHARS]
    return {"pregunta": question, "respuesta": reply, "salidas_de_herramientas": tools or "(ninguna)",
            "referencia": ref}


def parse(text: str) -> dict:
    """The judge's JSON, tolerating a ```json fence."""
    t = text.strip()
    if t.startswith("```"):
        t = t.strip("`").removeprefix("json").strip()
    data = json.loads(t)
    if not isinstance(data, dict):
        raise ValueError("the judge did not return a JSON object")
    return data


def _is_rate_limit(e: Exception) -> bool:
    text = f"{type(e).__name__} {e}".lower()
    return "429" in text or "resource_exhausted" in text or "rate" in text


def gemini_judge(model: str, api_key: str) -> Judge:
    """A judge backed by Gemini through its OpenAI-compatible endpoint. Waits and retries on rate limits."""
    from agent_framework import Agent
    from agent_framework_openai import OpenAIChatCompletionClient, OpenAIChatCompletionOptions

    client = OpenAIChatCompletionClient(model=model, api_key=api_key, base_url=GEMINI_OPENAI_URL)
    agent = Agent(client=client, name="juez", instructions=INSTRUCTIONS)
    options: OpenAIChatCompletionOptions = {"response_format": {"type": "json_object"}, "temperature": 0}

    async def judge(data: dict) -> dict:
        prompt = json.dumps(data, ensure_ascii=False)
        for attempt in range(RETRIES + 1):
            try:
                return parse((await agent.run(prompt, options=options)).text)
            except Exception as e:  # noqa: BLE001 - the case is reported without M2/M3, the run goes on
                if attempt == RETRIES or not (_is_rate_limit(e) or isinstance(e, ValueError)):
                    raise
                wait = 15 * (attempt + 1) if _is_rate_limit(e) else 1
                log.warning("judge %s, retrying in %s s", type(e).__name__, wait)
                await asyncio.sleep(wait)
        raise RuntimeError("unreachable")

    return judge
