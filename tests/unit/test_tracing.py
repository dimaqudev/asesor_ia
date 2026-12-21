"""What reaches LangSmith, checked with an in-memory exporter: one trace per turn with every step under it, inputs and
outputs only when sensitive data is on, and failures marked as errors with their exception."""
import json

import pytest
from opentelemetry import trace
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from advisor.sim.fake_alpaca import FakeAlpaca
from advisor.sim.scripted import place_from_ticket
from common import tracing
from common.settings import Settings
from tests.agent_support import FakeClock, make_advisor, make_store

EXPORTER = InMemorySpanExporter()


@pytest.fixture(scope="module", autouse=True)
def provider():
    current = trace.get_tracer_provider()
    if not isinstance(current, TracerProvider):
        p = TracerProvider()
        trace.set_tracer_provider(p)
        current = trace.get_tracer_provider()
    current.add_span_processor(tracing.ThreadProcessor())
    current.add_span_processor(SimpleSpanProcessor(EXPORTER))
    yield


@pytest.fixture
def spans():
    EXPORTER.clear()
    tracing.set_content(True)
    yield lambda: list(EXPORTER.get_finished_spans())
    tracing.set_content(False)


@pytest.fixture
def store(tmp_path):
    s = make_store(tmp_path, FakeClock())
    yield s
    s.close()


def by_name(spans, name):
    return [s for s in spans if s.name == name]


def attr(span, key):
    return span.attributes.get(key)


async def test_a_turn_is_one_trace_with_tools_policy_gateway_and_validation(store, spans):
    adv, llm, _ = make_advisor(store, [("preparar_orden", {"ticker": "MSFT", "cantidad": 5}), place_from_ticket()])
    sid = adv.open_session("C002")
    r = await adv.chat(sid, "Compra 5 MSFT")
    got = spans()
    turn = by_name(got, "turno")[0]
    assert {s.context.trace_id for s in got} == {turn.context.trace_id}          # everything in one trace
    assert r.otel_trace_id == format(turn.context.trace_id, "032x")
    assert attr(turn, "langsmith.span.kind") == "chain"
    assert attr(turn, "langsmith.metadata.thread_id") == sid
    assert attr(turn, "langsmith.metadata.ops_trace_id") == r.trace_id
    assert attr(turn, "langsmith.metadata.kind") == "pending_approval"
    assert turn.parent is None and {attr(s, "langsmith.metadata.thread_id") for s in got} == {sid}
    assert json.loads(attr(turn, "gen_ai.prompt")) == {"messages": [{"role": "user", "content": "Compra 5 MSFT"}]}
    assert json.loads(attr(turn, "gen_ai.completion"))["messages"] == [{"role": "assistant", "content": r.reply}]
    assert json.loads(attr(turn, "gen_ai.completion"))["pending"]["symbol"] == "MSFT"
    assert attr(turn, "gen_ai.usage.input_tokens") == 200
    tool = by_name(got, "tool:preparar_orden")[0]
    assert attr(tool, "langsmith.span.kind") == "tool" and tool.parent is not None
    assert json.loads(attr(tool, "gen_ai.prompt")) == {"ticker": "MSFT", "cantidad": 5}
    policy = by_name(got, "policy.evaluate")[0]
    assert attr(policy, "langsmith.metadata.verdict") == "suitable"
    assert by_name(got, "gateway:get_stock_latest_quote") and by_name(got, "validate")
    names = {s.context.span_id: s.name for s in got}
    parent = {s.name: names.get(s.parent.span_id) if s.parent else None for s in got}
    assert parent["tool:preparar_orden"] == "invoke_agent asesoria" and parent["invoke_agent asesoria"] == "turno"
    assert parent["policy.evaluate"] == "execute_tool preparar_orden" and parent["validate"] == "turno"


async def test_each_conversation_is_a_thread_even_inside_another_span(store, spans):
    adv, llm, _ = make_advisor(store, ["Uno.", "Dos.", "Tres."])
    first, second = adv.open_session("C002"), adv.open_session("C002")
    with trace.get_tracer("servidor").start_as_current_span("POST /v1/chat"):
        for sid, text in ((first, "a"), (first, "b"), (second, "c")):
            await adv.chat(sid, text)
    turns = by_name(spans(), "turno")
    assert all(t.parent is None for t in turns) and len({t.context.trace_id for t in turns}) == 3
    assert [attr(t, "langsmith.metadata.thread_id") for t in turns] == [first, first, second] and first != second
    agent = by_name(spans(), "invoke_agent asesoria")[0]
    assert attr(agent, "langsmith.span.kind") == "chain"                          # its tokens are not added twice


async def test_tool_errors_and_failed_steps_are_marked(store, spans):
    adv, llm, _ = make_advisor(store, [("fundamentales", {"ticker": "TSLA", "metricas": ["revenue"]}),
                                       ("buscar_conocimiento", {"consulta": "zzz qqq"}), "No hay datos."])
    await adv.chat(adv.open_session("C002"), "ingresos de Tesla")
    got = spans()
    bad = by_name(got, "tool:fundamentales")[0]
    assert bad.status.status_code == StatusCode.ERROR
    assert attr(bad, "langsmith.metadata.error_code") == "unknown_ticker"
    retrieval = by_name(got, "retrieval")[0]
    assert attr(retrieval, "langsmith.span.kind") == "retriever" and attr(retrieval, "langsmith.metadata.abstain")


async def test_market_outage_and_model_errors_carry_the_exception(store, spans):
    alpaca = FakeAlpaca(down=True, today=store.now().date())

    def fatal(_):
        raise ValueError("el modelo explotó")
    adv, llm, _ = make_advisor(store, [("get_stock_latest_quote", {"symbols": "MSFT"}), fatal], alpaca=alpaca)
    r = await adv.chat(adv.open_session("C002"), "precio")
    assert r.kind == "error"
    got = spans()
    turn = by_name(got, "turno")[0]
    assert turn.status.status_code == StatusCode.ERROR
    assert attr(turn, "langsmith.metadata.error_code") == "model_error"
    assert any(e.name == "exception" and "el modelo explotó" in e.attributes["exception.message"]
               for e in turn.events)
    mcp = by_name(got, "tool:get_stock_latest_quote")[0]
    assert mcp.status.status_code == StatusCode.ERROR and "ConnectionError" in attr(mcp, "langsmith.metadata.error")


async def test_contents_stay_out_unless_sensitive_data_is_on(store, spans):
    tracing.set_content(False)
    adv, llm, _ = make_advisor(store, ["Hola."])
    await adv.chat(adv.open_session("C002"), "dato privado del cliente")
    turn = by_name(spans(), "turno")[0]
    assert attr(turn, "gen_ai.prompt") is None and attr(turn, "gen_ai.completion") is None
    assert attr(turn, "langsmith.metadata.kind") == "answer"


async def test_order_decision_is_traced(store, spans):
    adv, llm, _ = make_advisor(store, [("preparar_orden", {"ticker": "MSFT", "cantidad": 5}), place_from_ticket(),
                                       "Listo."])
    sid = adv.open_session("C002")
    r = await adv.chat(sid, "Compra 5 MSFT")
    EXPORTER.clear()
    await adv.decide(sid, r.pending.request_id, True)
    got = spans()
    decision = by_name(got, "order.decision")[0]
    assert attr(decision, "langsmith.metadata.ticket_status") == "approved"
    place = by_name(got, "tool:place_stock_order")[0]
    assert attr(place, "langsmith.metadata.order_status") == "filled"
    assert by_name(got, "confirmación")


def test_setup_is_off_without_a_key():
    assert tracing.setup_langsmith(Settings(_env_file=None, langsmith_api_key=None)) is None
    assert tracing.setup_langsmith(Settings(_env_file=None, langsmith_api_key="x", langsmith_tracing=False)) is None
