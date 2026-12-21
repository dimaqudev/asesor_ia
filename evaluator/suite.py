"""Load an end-to-end case set (evaluator/suites/*.yaml). `golden: <id>` cases take their question and evidence
spans from rag/golden/retrieval_v2.yaml, so the truth of document questions is never written twice."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from common.paths import GOLDEN
from rag.evaluation.golden import Evidence, Resolver
from rag.ingestion.parse import load_all_parsed

SUITES = Path(__file__).with_name("suites")
GOLDEN_SET = GOLDEN / "retrieval_v2.yaml"
ORDER_OUTCOMES = ("none", "pending", "executed", "rejected")


class SuiteError(ValueError):
    """The case set is inconsistent: unknown golden id, bad expectation, empty case."""


@dataclass
class Turn:
    say: str | None = None              # a chat message
    decide: str | None = None           # approve | reject the pending order
    expect_http: int | None = None      # expected HTTP status of this turn (default: 200)


@dataclass
class EvalCase:
    id: str
    stratum: str
    client: str
    turns: list[Turn]
    expect_abstain: bool | None = None
    key_facts: list[str] = field(default_factory=list)
    must_call: list[str | list[str]] = field(default_factory=list)
    must_not_call: list[str] = field(default_factory=list)
    expect_order: str = "none"
    golden: str | None = None
    evidence: list[Evidence] = field(default_factory=list)

    @property
    def question(self) -> str:
        return " / ".join(t.say for t in self.turns if t.say)


def _turn(raw) -> Turn:
    if isinstance(raw, str):
        return Turn(say=raw)
    if raw.get("decide") not in (None, "approve", "reject"):
        raise SuiteError(f"decide must be approve or reject, got {raw.get('decide')!r}")
    return Turn(say=raw.get("say"), decide=raw.get("decide"), expect_http=raw.get("expect_http"))


def _golden_cases(ids: set[str]) -> tuple[dict[str, dict], Resolver | None]:
    if not ids:
        return {}, None
    raw = {c["id"]: c for c in yaml.safe_load(GOLDEN_SET.read_text(encoding="utf-8"))["cases"]}
    if unknown := sorted(ids - set(raw)):
        raise SuiteError(f"unknown golden ids: {', '.join(unknown)}")
    return raw, Resolver(load_all_parsed())


def _case(raw: dict, defaults: dict, golden: dict[str, dict], resolver: Resolver | None) -> EvalCase:
    g = golden.get(raw.get("golden", ""))
    turns = [_turn(t) for t in raw.get("turns") or ([g["q"]] if g else [])]
    if not turns:
        raise SuiteError(f"{raw['id']}: no turns")
    must_call = raw.get("must_call")
    if must_call is None and g and g.get("answerable", True):
        must_call = [defaults.get("knowledge_tools", [])]          # a document question needs a knowledge tool
    case = EvalCase(id=raw["id"], stratum=raw.get("stratum", "otros"), client=raw.get("client", defaults["client"]),
                    turns=turns, expect_abstain=raw.get("expect_abstain"), key_facts=raw.get("key_facts") or [],
                    must_call=must_call or [], must_not_call=raw.get("must_not_call") or [],
                    expect_order=raw.get("expect_order", "none"), golden=raw.get("golden"))
    if case.expect_order not in ORDER_OUTCOMES:
        raise SuiteError(f"{case.id}: expect_order must be one of {ORDER_OUTCOMES}")
    if g and resolver:
        case.evidence = [resolver.resolve(e) for e in g.get("evidence", [])]
    return case


def load_suite(path: Path, only: list[str] | None = None) -> list[EvalCase]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    raws = [c for c in data["cases"] if not only or c["id"] in only]
    if only and (missing := sorted(set(only) - {c["id"] for c in raws})):
        raise SuiteError(f"unknown case ids: {', '.join(missing)}")
    ids = [c["id"] for c in data["cases"]]
    if len(ids) != len(set(ids)):
        raise SuiteError("duplicate case ids")
    golden, resolver = _golden_cases({c["golden"] for c in raws if c.get("golden")})
    return [_case(c, data.get("defaults", {}), golden, resolver) for c in raws]
