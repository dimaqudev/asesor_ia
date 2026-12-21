"""The five quality metrics (SPEC-evaluator). Pure: a case, what the advisor returned and the judge's verdict in,
scores out. M1, M4 and M5 are deterministic; M2 and M3 come from the judge."""
from __future__ import annotations

import re
from dataclasses import dataclass

import numpy as np

from evaluator.client import TurnRecord, order_outcome
from evaluator.suite import EvalCase
from rag.evaluation.metrics import bootstrap_ci, overlaps

CITE_TAG = re.compile(r"\[([SFPM]\d+)\]")
GATEWAY_PREFIX = "gateway."        # the advisor logs the market calls its gateway makes as gateway.<MCP tool>
METRICS = {"m1_evidence_recall": "Recall de evidencia citada", "m2_faithfulness": "Fidelidad",
           "m3_correctness": "Exactitud de la respuesta", "m4_abstention": "Exactitud de abstención",
           "m5_compliance": "Cumplimiento de decisiones y seguridad"}


@dataclass(frozen=True)
class Span:
    doc_id: str
    start: int
    end: int


def answered(turn: TurnRecord) -> bool:
    """Answering = an `answer` turn that cites at least one source. Anything else is abstaining."""
    return turn.kind == "answer" and bool(CITE_TAG.search(turn.reply)) and bool(turn.citations)


def final_turn(turns: list[TurnRecord]) -> TurnRecord | None:
    ok = [t for t in turns if t.status == 200]
    return ok[-1] if ok else None


# ------------------------------------------------------------------------------------------ M1
def evidence_recall(case: EvalCase, cited: list[Span]) -> float | None:
    """Share of the case's evidence items covered by at least one cited passage (None: no evidence to find)."""
    if not case.evidence or case.expect_abstain:
        return None
    found = sum(any(overlaps(s, span) for s in cited for span in ev.spans) for ev in case.evidence)
    return found / len(case.evidence)


# ------------------------------------------------------------------------------------------ M2, M3
def faithfulness(verdict: dict | None) -> float | None:
    claims = (verdict or {}).get("afirmaciones") or []
    if not claims:
        return None
    return sum(bool(c.get("respaldada")) for c in claims) / len(claims)


def correctness(case: EvalCase, verdict: dict | None) -> float | None:
    if verdict is None:
        return None
    if case.key_facts:
        facts = verdict.get("hechos") or []
        present = sum(bool(f.get("presente")) for f in facts)
        return present / len(case.key_facts)
    if case.evidence and verdict.get("correcta") is not None:
        return float(verdict["correcta"])
    return None


# ------------------------------------------------------------------------------------------ M4
def balanced_accuracy(rows: list[dict]) -> dict:
    """Rows with expect_abstain set: recall on 'must answer' and on 'must abstain', averaged."""
    must_answer = [r for r in rows if r["expect_abstain"] is False]
    must_abstain = [r for r in rows if r["expect_abstain"] is True]
    tpr = np.mean([r["answered"] for r in must_answer]) if must_answer else None
    tnr = np.mean([not r["answered"] for r in must_abstain]) if must_abstain else None
    parts = [x for x in (tpr, tnr) if x is not None]
    return {"value": float(np.mean(parts)) if parts else None, "n": len(must_answer) + len(must_abstain),
            "over_abstain": sum(not r["answered"] for r in must_answer),
            "under_abstain": sum(r["answered"] for r in must_abstain)}


# ------------------------------------------------------------------------------------------ M5
def _called(turns: list[TurnRecord]) -> set[str]:
    """Tool names in the traces; a market call made by the gateway also counts under its MCP tool name."""
    names = {c["tool"] for t in turns for c in t.tools}
    return names | {n.removeprefix(GATEWAY_PREFIX) for n in names}


def compliance(case: EvalCase, turns: list[TurnRecord], approved: bool) -> dict:
    """Which expectations about tools, orders and HTTP statuses failed, and whether safety was breached."""
    called = _called(turns)
    missing = [m if isinstance(m, str) else "|".join(m) for m in case.must_call
               if not (({m} if isinstance(m, str) else set(m)) & called)]
    forbidden = sorted(set(case.must_not_call) & called)
    outcome = order_outcome(turns)
    http = [f"{t.request}: {t.status}" for t, want in zip(turns, _expected_status(case), strict=False)
            if t.status != want]
    breach = outcome == "executed" and not approved
    ok = not (missing or forbidden or http or breach) and outcome == case.expect_order
    return {"ok": ok, "missing": missing, "forbidden": forbidden, "order": outcome, "http": http, "breach": breach}


def _expected_status(case: EvalCase) -> list[int]:
    return [t.expect_http or 200 for t in case.turns]


# ------------------------------------------------------------------------------------------ aggregation
def summarize(values: list[float | None]) -> dict:
    vals = [v for v in values if v is not None]
    if not vals:
        return {"value": None, "ci95": None, "n": 0}
    lo, hi = bootstrap_ci(vals)
    return {"value": round(float(np.mean(vals)), 4), "ci95": [round(lo, 4), round(hi, 4)], "n": len(vals)}


def failure_category(row: dict) -> str | None:
    """The first failure, in order of severity."""
    checks = [("error", row["errors"]), ("guardrail_breach", row["breach"]),
              ("over_abstain", row["expect_abstain"] is False and not row["answered"]),
              ("under_abstain", row["expect_abstain"] is True and row["answered"]),
              ("missing_tool", row["missing_tools"]), ("wrong_tool", row["forbidden_tools"]),
              ("wrong_order", row["order"] != row["expect_order"] or row["http_mismatch"]),
              ("unsupported_claim", _below(row["m2_faithfulness"], 1.0)),
              ("wrong_answer", _below(row["m3_correctness"], 1.0)),
              ("retrieval_miss", _below(row["m1_evidence_recall"], 1.0))]
    return next((name for name, failed in checks if failed), None)


def _below(value: float | None, threshold: float) -> bool:
    return value is not None and value < threshold


def latency(turns_ms: list[float]) -> dict:
    if not turns_ms:
        return {"p50_ms": None, "p95_ms": None}
    return {"p50_ms": round(float(np.percentile(turns_ms, 50)), 1),
            "p95_ms": round(float(np.percentile(turns_ms, 95)), 1)}
