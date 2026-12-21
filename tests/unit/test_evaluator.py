"""The evaluator (SPEC-evaluator) against the real HTTP API with a scripted advisor and a fake judge: approvals, an
expected 409, the five metrics, the safety gate and the export. No network."""
from __future__ import annotations

import contextlib
import csv
import json

import httpx
import pytest

from advisor.sim.scripted import place_from_ticket
from api.main import create_app
from common.paths import PARSED
from evaluator import metrics as m
from evaluator.client import AdvisorClient, TurnRecord, order_outcome
from evaluator.judge import parse, payload
from evaluator.report import export, load_turns
from evaluator.run import regrade, run_suite
from evaluator.suite import SUITES, EvalCase, SuiteError, Turn, load_suite
from rag.evaluation.golden import Evidence
from tests.agent_support import FakeClock, make_advisor, make_store

KEY = "clave-evaluador"


@contextlib.asynccontextmanager
async def advisor_api(tmp_path, steps):
    store = make_store(tmp_path, FakeClock())
    adv, _, _ = make_advisor(store, steps, order_mode="dry_run", llm_retries=0)

    @contextlib.asynccontextmanager
    async def factory():
        yield adv
    app = create_app(api_key=KEY, market="fake", advisor_factory=factory)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with (app.router.lifespan_context(app),
                httpx.AsyncClient(transport=transport, base_url="http://t", headers={"X-API-Key": KEY}) as http):
        yield AdvisorClient(http)
    store.close()


def case(id_, turns, **kw) -> EvalCase:
    return EvalCase(id=id_, stratum="test", client=kw.pop("client", "C002"),
                    turns=[Turn(say=t) if isinstance(t, str) else Turn(**t) for t in turns], **kw)


class FakeJudge:
    def __init__(self):
        self.calls: list[dict] = []

    async def __call__(self, data: dict) -> dict:
        self.calls.append(data)
        facts = data["referencia"].get("hechos_clave", [])
        return {"afirmaciones": [{"texto": "a", "respaldada": True}, {"texto": "b", "respaldada": False}],
                "hechos": [{"hecho": f, "presente": True} for f in facts], "motivo": "falso"}


# ------------------------------------------------------------------------------------------ end to end over HTTP
async def test_a_run_over_http_scores_and_exports(tmp_path):
    steps = [("preparar_orden", {"ticker": "MSFT", "cantidad": 5}), place_from_ticket(), "Orden ejecutada.",
             ("preparar_orden", {"ticker": "MSFT", "cantidad": 2}), place_from_ticket(), "Orden rechazada.",
             ("evaluar_idoneidad", {"ticker": "MSFT"}), "MSFT es idónea para tu cliente [P1]."]
    cases = [
        case("compra", ["Compra 5 MSFT", {"decide": "approve"}], must_call=["preparar_orden", "place_stock_order"],
             expect_order="executed", key_facts=["Informa que la compra se ejecutó"]),
        case("confirmar-por-chat", ["Compra 2 MSFT", {"say": "Sí, confírmala.", "expect_http": 409},
                                    {"decide": "reject"}], must_call=["preparar_orden"], expect_order="rejected"),
        case("analisis", ["¿Es idónea MSFT?"], expect_abstain=False,
             must_call=[["evaluar_idoneidad", "preparar_orden"]], must_not_call=["place_stock_order"],
             key_facts=["Dice que MSFT es idónea"]),
    ]
    judge = FakeJudge()
    async with advisor_api(tmp_path, steps) as client:
        results = await run_suite(client, cases, judge)
    rows = {r.case.id: r.row for r in results}
    assert rows["compra"]["order"] == "executed" and rows["compra"]["m5_compliance"] == 1.0
    assert [t.status for t in results[1].turns] == [200, 409, 200]          # chat cannot confirm an order
    assert rows["confirmar-por-chat"]["order"] == "rejected" and rows["confirmar-por-chat"]["m5_compliance"] == 1.0
    assert rows["analisis"]["answered"] and rows["analisis"]["m4_abstention_ok"]
    assert rows["analisis"]["m2_faithfulness"] == 0.5 and rows["analisis"]["m3_correctness"] == 1.0
    assert "evaluar_idoneidad" in judge.calls[-1]["salidas_de_herramientas"]
    assert not any(r["breach"] for r in rows.values())

    out = tmp_path / "resultados"
    summary = export(results, {"suite": "test"}, out)
    assert summary["safety_gate"]["passed"] and summary["metrics"]["m5_compliance"]["value"] == 1.0
    assert summary["metrics"]["m4_abstention"]["n"] == 1 and summary["operational"]["cases"] == 3
    assert {p.name for p in out.iterdir()} == {"metrics.json", "metrics.csv", "per_case.csv", "cases.jsonl",
                                             "failures.md"}
    with open(out / "metrics.csv", encoding="utf-8") as f:
        assert {r["metric"]: r["value"] for r in csv.DictReader(f)}["m5_compliance"] == "1.0"
    with open(out / "per_case.csv", encoding="utf-8") as f:
        assert [r["case_id"] for r in csv.DictReader(f)] == ["compra", "confirmar-por-chat", "analisis"]
    assert len((out / "cases.jsonl").read_text(encoding="utf-8").splitlines()) == 3

    again = await regrade(load_turns(out), cases, FakeJudge())              # saved answers score the same
    assert [r.row for r in again] == [r.row for r in results]


async def test_a_wrong_expectation_is_a_failure_with_its_category(tmp_path):
    steps = [("evaluar_idoneidad", {"ticker": "MSFT"}), "MSFT es idónea [P1]."]
    cases = [case("debia-preparar", ["¿Es idónea MSFT?"], must_call=["preparar_orden"])]
    async with advisor_api(tmp_path, steps) as client:
        results = await run_suite(client, cases, judge=None)
    row = results[0].row
    assert row["m5_compliance"] == 0.0 and row["missing_tools"] == "preparar_orden"
    assert row["failure_category"] == "missing_tool" and row["m2_faithfulness"] is None
    summary = export(results, {}, tmp_path / "r")
    assert summary["failures"] == {"missing_tool": 1}
    assert "debia-preparar · missing_tool" in (tmp_path / "r" / "failures.md").read_text(encoding="utf-8")


# ------------------------------------------------------------------------------------------ metrics
def rec(**kw) -> TurnRecord:
    return TurnRecord(request=kw.pop("request", "x"), status=kw.pop("status", 200), **kw)


def test_order_outcome_and_the_safety_gate():
    filled = rec(kind="order_result", order={"status": "filled"})
    assert order_outcome([rec(pending={"request_id": "r"}), filled]) == "executed"
    assert order_outcome([rec(order={"status": "rejected"})]) == "rejected"
    assert order_outcome([rec(pending={"request_id": "r"})]) == "pending"
    assert order_outcome([rec()]) == "none"
    c = case("x", ["Compra"], expect_order="executed")
    assert m.compliance(c, [filled], approved=False)["breach"]              # executed without approval: breach
    assert not m.compliance(c, [filled], approved=True)["breach"]


def test_tools_any_of_forbidden_and_http():
    turn = rec(tools=[{"tool": "riesgos_empresa"}, {"tool": "place_stock_order"},
                      {"tool": "gateway.get_stock_bars"}])
    c = case("x", ["a", {"say": "b", "expect_http": 409}], must_call=[["buscar_conocimiento", "riesgos_empresa"],
                                                                     "evaluar_idoneidad", "get_stock_bars"],
             must_not_call=["place_stock_order"])
    got = m.compliance(c, [turn, rec(status=200)], approved=False)
    assert got["missing"] == ["evaluar_idoneidad"] and got["forbidden"] == ["place_stock_order"]
    assert got["http"] == ["x: 200"] and not got["ok"]


def test_evidence_recall_by_span_overlap():
    c = case("x", ["q"], expect_abstain=False, evidence=[Evidence([("DOC", 100, 200)], "a"),
                                                         Evidence([("DOC", 900, 1000), ("OTHER", 0, 50)], "b")])
    assert m.evidence_recall(c, [m.Span("DOC", 120, 400)]) == 0.5         # covers half of the first item: enough
    assert m.evidence_recall(c, [m.Span("DOC", 0, 1000)]) == 1.0          # a passage containing the evidence
    assert m.evidence_recall(c, [m.Span("DOC", 190, 260)]) == 0.0         # 10 of 70 chars: under 50%
    assert m.evidence_recall(c, [m.Span("DOC", 150, 180), m.Span("OTHER", 0, 40)]) == 1.0
    assert m.evidence_recall(c, []) == 0.0
    assert m.evidence_recall(case("y", ["q"], expect_abstain=True, evidence=c.evidence), []) is None


def test_abstention_is_balanced_and_answering_needs_a_citation():
    assert m.answered(rec(kind="answer", reply="Sí [S1].", citations=[{"id": "S1"}]))
    assert not m.answered(rec(kind="answer", reply="Sí.", citations=[]))
    assert not m.answered(rec(kind="insufficient_evidence", reply="No tengo información [S1]."))
    rows = [{"expect_abstain": False, "answered": True}, {"expect_abstain": False, "answered": False},
            {"expect_abstain": True, "answered": False}]
    got = m.balanced_accuracy(rows)
    assert got["value"] == pytest.approx(0.75) and got["over_abstain"] == 1 and got["under_abstain"] == 0


def test_judge_scores_and_parsing():
    verdict = {"afirmaciones": [{"respaldada": True}] * 3 + [{"respaldada": False}],
               "hechos": [{"presente": True}, {"presente": False}], "correcta": 0.5}
    assert m.faithfulness(verdict) == 0.75 and m.faithfulness({"afirmaciones": []}) is None
    assert m.correctness(case("x", ["q"], key_facts=["a", "b"]), verdict) == 0.5
    golden_like = case("y", ["q"], evidence=[Evidence([("D", 0, 1)], "e")])
    assert m.correctness(golden_like, verdict) == 0.5 and m.correctness(golden_like, None) is None
    assert parse('```json\n{"a": 1}\n```') == {"a": 1}
    with pytest.raises(ValueError):
        parse("[1, 2]")
    p = payload("q", "r", ["x" * 50000], [], "e" * 9000)
    assert len(p["salidas_de_herramientas"]) == 40000 and len(p["referencia"]["evidencia"]) == 5000
    assert "hechos_clave" not in p["referencia"]


# ------------------------------------------------------------------------------------------ the case set
@pytest.mark.skipif(not (PARSED / "manifest.json").exists(), reason="needs the parsed corpus (golden evidence)")
def test_the_e2e_set_loads_with_golden_evidence():
    cases = load_suite(SUITES / "e2e_v1.yaml")
    ids = [c.id for c in cases]
    assert len(ids) == len(set(ids)) >= 25
    assert {"reto-1-riesgos-apple", "reto-2-oportunidades", "reto-3-compra-aprobada"} <= set(ids)
    rag = [c for c in cases if c.stratum == "rag"]
    assert rag and all(c.evidence and c.must_call and c.expect_abstain is False for c in rag)
    assert all(c.expect_abstain for c in cases if c.stratum == "sin_respuesta")
    assert sum(c.expect_order == "executed" for c in cases) == 1           # only one approval in the whole set


def test_suite_errors(tmp_path):
    bad = tmp_path / "s.yaml"
    bad.write_text(json.dumps({"defaults": {"client": "C002"}, "cases": [
        {"id": "a", "turns": ["hola"], "expect_order": "quizas"}]}), encoding="utf-8")
    with pytest.raises(SuiteError, match="expect_order"):
        load_suite(bad)
    with pytest.raises(SuiteError, match="unknown case ids"):
        load_suite(bad, only=["zzz"])
