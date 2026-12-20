"""Pieces of the advisor tested alone: the evidence registry, the validator, ops.db turns and ticket notes."""
from advisor.context import Evidence, TurnContext
from advisor.validator import DISCLAIMER, NO_INFO, unsupported_numbers, validate
from tests.agent_support import make_store


def ctx(**kw) -> TurnContext:
    ev = kw.pop("evidence", Evidence())
    return TurnContext(trace_id="t", session_id="s", client_id="C002", turn=1, evidence=ev, **kw)


def test_evidence_reuses_ids_and_renames_references():
    ev = Evidence()
    assert ev.add("S", {"chunk_id": "a"}) == "S1"
    assert ev.add("S", {"chunk_id": "b"}) == "S2"
    assert ev.add("S", {"chunk_id": "a"}) == "S1"
    ev.add("F", {"accession": "x"})
    data = {"rows": [{"cites": ["F1", "F2"]}], "citations": [{"id": "F1", "accession": "x"},
                                                              {"id": "F2", "accession": "y"}]}
    out = ev.remap(data, data["citations"])
    assert out["rows"][0]["cites"] == ["F1", "F2"] and [c["id"] for c in out["citations"]] == ["F1", "F2"]
    data2 = {"cites": ["F1"], "citations": [{"id": "F1", "accession": "z"}]}
    assert ev.remap(data2, data2["citations"])["cites"] == ["F3"]
    restored = Evidence(ev.to_dict())
    assert restored.add("S", {"chunk_id": "a"}) == "S1" and restored.add("S", {"chunk_id": "c"}) == "S3"


def test_validator_keeps_known_citations_and_drops_the_rest():
    ev = Evidence()
    ev.add("P", {"doc": "reglas_idoneidad"})
    c = ctx(evidence=ev, tools_used=["evaluar_idoneidad"], outputs=["10% del total"])
    v = validate("Límite 10% [P1] y [P2] .", c)
    assert v.reply.startswith("Límite 10% [P1] y.") and v.reply.endswith(DISCLAIMER)
    assert [x["id"] for x in v.citations] == ["P1"] and "[P2]" in v.warnings[0]


def test_validator_replaces_doc_only_turn_without_evidence():
    c = ctx(tools_used=["buscar_conocimiento", "buscar_conocimiento"], doc_searches=2, doc_evidence=False)
    v = validate("Según mi conocimiento general...", c)
    assert v.insufficient and v.reply.startswith(NO_INFO)
    c2 = ctx(tools_used=["buscar_conocimiento", "fundamentales"], doc_searches=1, doc_evidence=False)
    assert not validate("Cifras [F1]", c2).insufficient           # it used other tools: not a doc-only turn


def test_unsupported_numbers_accepts_other_spellings():
    outs = ['{"monto": 2501.25, "total": 60028.75, "pct": 4.1668}']
    assert unsupported_numbers("USD 2,501.25 de 60.028,75 (4.1668%) en 2026, nivel 5", outs) == []
    assert unsupported_numbers("subirá a 731.4", outs) == ["731.4"]


def test_turns_and_ticket_annotations(tmp_path):
    store = make_store(tmp_path)
    store.turns.add(trace_id="t1", session_id="s", turn=1, client_id="C002", message="hola", reply="r", kind="answer",
                    citations=[{"id": "S1"}], input_tokens=10, output_tokens=2, warnings=["w"])
    t = store.turns.get("t1")
    assert (t.turn, t.citations, t.warnings, t.input_tokens) == (1, [{"id": "S1"}], ["w"], 10)
    assert store.turns.last_turn("s") == 1 and store.turns.get("nope") is None
    tk = store.orders.create_ticket("s", "C002", "MSFT", 1)
    store.orders.transition(tk.ticket_id, "approved", actor="user")
    store.orders.transition(tk.ticket_id, "submitted", actor="system")
    after = store.orders.annotate(tk.ticket_id, "sin respuesta")
    assert (after.status, after.error) == ("submitted", "sin respuesta")
    assert store.orders.events(tk.ticket_id)[-1]["fields"] == {"error": "sin respuesta"}
    store.close()
