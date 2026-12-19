"""Golden sets and catalog (evaluation/retrieval): v1 stays frozen inside v2, new cases are marked for review, and
evidence is resolved by structure (section ids, literal quotes), never trusted as written."""
from __future__ import annotations

import collections
import json

import pytest
import yaml

from common.paths import GOLDEN
from evaluation.retrieval import catalog, golden, run
from evaluation.retrieval.golden import Resolver, load_golden, split_for
from ingestion import parse
from ingestion.parse import ParsedDoc, Section

V1, V2 = GOLDEN / "retrieval_v1.yaml", GOLDEN / "retrieval_v2.yaml"


def _cases(path) -> dict[str, dict]:
    return {c["id"]: c for c in yaml.safe_load(path.read_text(encoding="utf-8"))["cases"]}


def test_v2_is_v1_plus_reviewed_bap_cases_and_u07_relabelled():
    v1, v2 = _cases(V1), _cases(V2)
    assert {k for k in v1 if v2[k] != v1[k]} == {"u07"}
    assert v1["u07"]["answerable"] is False and v2["u07"].get("answerable", True)
    assert {k: v2["u07"][k] for k in ("q", "group")} == {k: v1["u07"][k] for k in ("q", "group")}   # same split
    new = [v2[k] for k in v2.keys() - v1.keys()]
    assert 4 <= len(new) <= 6
    assert not any("status" in c for c in v2.values())        # all reviewed
    assert {c["group"] for c in new} == {"bap-20f"} and split_for("bap-20f") == "dev"
    evidence = [e for c in new for e in c["evidence"]]
    assert all(e["doc"].startswith("BAP_") and ("section_id" in e or "quote" in e) for e in evidence)


def _doc() -> ParsedDoc:
    text = "Intro\nalpha body\nRisks\nbeta  body"
    return ParsedDoc("D", {"doc_type": "x", "sha256": "0" * 64}, text, [],
                     [Section(1, "Intro", 0, 17), Section(1, "Risks", 17, len(text))])


def test_resolver_checks_section_id_against_the_title():
    r = Resolver([_doc()])
    assert r.resolve({"doc": "D", "section_id": "D#s0001", "section": "Risks"}).spans == [("D", 17, 33)]
    with pytest.raises(ValueError, match="evidence not found"):        # ids renumbered by a re-parse
        r.resolve({"doc": "D", "section_id": "D#s0000", "section": "Risks"})
    with pytest.raises(ValueError, match="evidence not found"):
        r.resolve({"doc": "D", "quote": "gamma"})


def test_several_quotes_mean_any_passage_but_all_must_exist():
    r = Resolver([_doc()])
    assert r.resolve({"doc": "D", "quote": ["alpha body", "beta body"]}).spans == [("D", 6, 16), ("D", 23, 33)]
    with pytest.raises(ValueError, match="gamma"):
        r.resolve({"doc": "D", "quote": ["alpha body", "gamma"]})


def test_unknown_status_is_rejected(tmp_path, monkeypatch):
    monkeypatch.setattr(golden, "load_all_parsed", lambda: [_doc()])
    case = {"id": "a", "q": "?", "lang": "en", "stratum": "s", "group": "g",
            "evidence": [{"doc": "D", "quote": "beta"}]}
    path = tmp_path / "g.yaml"
    path.write_text(yaml.safe_dump({"cases": [case]}), encoding="utf-8")
    assert load_golden(str(path))[0].status == "reviewed"
    path.write_text(yaml.safe_dump({"cases": [{**case, "status": "maybe"}]}), encoding="utf-8")
    with pytest.raises(ValueError, match="unknown status"):
        load_golden(str(path))


def test_parent_comparison_only_uses_the_same_golden(tmp_path):
    for sub, g, mrr in (("dev", "v1.yaml", 0.5), ("dev@v2", "v2.yaml", 1.0)):
        d = tmp_path / "results" / sub
        d.mkdir(parents=True)
        (d / "metrics.json").write_text(json.dumps({"golden": g}), encoding="utf-8")
        (d / "per_query.csv").write_text(f"id,answerable,mrr@k\nx,True,{mrr}\n", encoding="utf-8")
    assert run._parent_rows(tmp_path, "dev", "v1.yaml")[0]["mrr@k"] == 0.5
    assert run._parent_rows(tmp_path, "dev", "v2.yaml")[0]["mrr@k"] == 1.0
    assert run._parent_rows(tmp_path, "dev", "v3.yaml") == []
    assert run._parent_rows(tmp_path, "test", "v1.yaml") == []


# ------------------------------------------------------------------ real corpus
@pytest.fixture(scope="module")
def corpus():
    if not (parse.PARSED / "manifest.json").exists():
        pytest.skip("no parsed corpus (set ASESORIA_CORPUS_DIR or run ingestion.parse)")


@pytest.mark.parametrize("path", [V1, V2], ids=["v1", "v2"])
def test_every_evidence_span_resolves_on_the_corpus(corpus, path):
    cases = load_golden(str(path))           # raises listing any unresolved evidence
    assert len(cases) == len(_cases(path))
    assert all(e.spans for c in cases for e in c.evidence)
    assert all(len(e.spans) == 1 for c in cases if c.group == "bap-20f" for e in c.evidence)


def test_catalog_matches_the_versioned_file_and_includes_the_20f(corpus):
    items = catalog.build_catalog()
    versioned = [json.loads(x) for x in (GOLDEN / "catalog.jsonl").read_text(encoding="utf-8").splitlines()]
    assert items == versioned
    risks = collections.Counter(i["doc_id"] for i in items if i["kind"] == "risk_factor")
    assert risks["AAPL_10-K_2026-09-26"] == 28 and risks["BAP_20-F_2025-12-31"] == 26
