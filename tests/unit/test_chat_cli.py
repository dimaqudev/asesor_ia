"""The terminal chat end to end with a scripted LLM: a question, an order confirmed with 's', and the commands."""
import functools

import scripts.chat as chat
from advisor.sim.scripted import ScriptedChatClient, place_from_ticket
from common.settings import get_settings


async def test_chat_session_with_an_order(tmp_path, monkeypatch, capsys):
    llm = ScriptedChatClient([("obtener_perfil_cliente", {}), "Tu cliente es moderado.",
                              ("preparar_orden", {"ticker": "MSFT", "cantidad": 5}), place_from_ticket(),
                              "Orden ejecutada (simulada)."])
    monkeypatch.setenv("LANGSMITH_TRACING", "false")          # never export from tests, even with a key in .env
    get_settings.cache_clear()
    monkeypatch.setattr(chat, "open_advisor", functools.partial(chat.open_advisor, chat_client=llm))
    inputs = iter(["/clientes", "¿Qué perfil tiene?", "/traza", "Compra 5 MSFT", "x", "s", "/sesion", "/salir"])

    async def fake_ask(prompt):
        return next(inputs)
    monkeypatch.setattr(chat, "ask", fake_ask)
    assert await chat.main(["--db", str(tmp_path / "ops.db"), "--kb", "offline"]) == 0
    out = capsys.readouterr().out
    assert "C001 · Cliente conservador · conservador" in out
    assert "Tu cliente es moderado." in out and "obtener_perfil_cliente" in out
    assert "ORDEN POR CONFIRMAR: Compra de 5 MSFT" in out
    assert "orden filled (simulada)" in out and "Orden ejecutada (simulada)." in out
    assert "LangSmith: apagado" in out
    get_settings.cache_clear()


async def test_switching_client_and_bad_commands(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv("LANGSMITH_TRACING", "false")
    get_settings.cache_clear()
    llm = ScriptedChatClient(["Respuesta."])
    monkeypatch.setattr(chat, "open_advisor", functools.partial(chat.open_advisor, chat_client=llm))
    inputs = iter(["/traza", "/cliente", "/cliente C999", "/cliente c003", "/sesion", "/otro", "/salir"])

    async def fake_ask(prompt):
        return next(inputs)
    monkeypatch.setattr(chat, "ask", fake_ask)
    assert await chat.main(["--db", str(tmp_path / "ops.db"), "--kb", "offline"]) == 0
    out = capsys.readouterr().out
    assert out.count("uso: /cliente C003") == 2                    # no id, unknown id
    assert "con C003" in out and "cliente C003" in out.split("nueva sesión")[-1]
    assert "Respuesta." in out                                     # an unknown /command is a message to the agent
    get_settings.cache_clear()
