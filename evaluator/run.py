"""Run a case set against the advisor and score it: one fresh session per case, the scripted approvals, the trace of
every turn, one judge call per answered case. The advisor is reached only through `AdvisorClient`."""
from __future__ import annotations

import json
import logging
from dataclasses import dataclass, field

from evaluator import metrics as m
from evaluator.client import APPROVED, AdvisorClient, TurnRecord
from evaluator.evidence import cited_passages, cited_spans, reference_text
from evaluator.judge import Judge, payload
from evaluator.suite import EvalCase

log = logging.getLogger(__name__)
MAX_RESULT_CHARS = 8192            # what the trace keeps of a tool result (ops.store.MAX_RESULT_BYTES)


@dataclass
class CaseResult:
    case: EvalCase
    turns: list[TurnRecord]
    approved: bool
    verdict: dict | None = None
    judge_error: str | None = None
    row: dict = field(default_factory=dict)


async def play(client: AdvisorClient, case: EvalCase) -> tuple[list[TurnRecord], bool]:
    """Send the case's turns in order. A decision answers the order the advisor last left pending."""
    sid = await client.open_session(case.client)
    turns: list[TurnRecord] = []
    pending: dict | None = None
    approved = False
    for t in case.turns:
        if t.decide and not pending:
            turns.append(TurnRecord(request=f"[{t.decide}]", status=0, error_code="sin_orden_pendiente"))
            continue
        if t.decide and pending:
            approved = approved or t.decide == "approve"
            rec = await client.decide(sid, pending["request_id"], t.decide == "approve")
        else:
            rec = await client.chat(sid, t.say or "")
        turns.append(rec)
        if rec.status == 200:
            pending = rec.pending
    return turns, approved


def _tool_outputs(turns: list[TurnRecord]) -> list[str]:
    """What the advisor's tools returned, for the judge: its own tools first, then the raw market calls its gateway
    made (long price series), each cut so that one call cannot crowd out the rest."""
    calls = sorted((c for t in turns for c in t.tools), key=lambda c: c["tool"].startswith(m.GATEWAY_PREFIX))
    return [f"{c['tool']}({json.dumps(c.get('args'), ensure_ascii=False)[:300]}) -> "
            f"{(c.get('result') or c.get('error') or '')[:MAX_RESULT_CHARS]}" for c in calls]


def _needs_judge(case: EvalCase, final: TurnRecord | None) -> bool:
    if final is None or final.kind == "error":
        return False
    return not (case.expect_abstain is True and not m.answered(final))       # a correct abstention has no claims


async def grade(case: EvalCase, turns: list[TurnRecord], approved: bool, judge: Judge | None) -> CaseResult:
    result = CaseResult(case, turns, approved)
    final = m.final_turn(turns)
    if judge and final is not None and _needs_judge(case, final):
        reference = reference_text(case.evidence) if case.evidence and not case.key_facts else None
        try:
            passages = [p for t in turns for p in cited_passages(t.citations)]
            result.verdict = await judge(payload(case.question, final.reply, passages + _tool_outputs(turns),
                                                 case.key_facts, reference))
        except Exception as e:  # noqa: BLE001 - reported per case, the run goes on
            log.warning("judge failed on %s: %s", case.id, e)
            result.judge_error = f"{type(e).__name__}: {e}"[:300]
    result.row = _row(result, final)
    return result


def _row(r: CaseResult, final: TurnRecord | None) -> dict:
    case, turns = r.case, r.turns
    comp = m.compliance(case, turns, r.approved)
    is_answer = bool(final and m.answered(final))
    row = {"case_id": case.id, "stratum": case.stratum, "client": case.client, "question": case.question,
           "expect_abstain": case.expect_abstain, "answered": is_answer,
           "m1_evidence_recall": m.evidence_recall(case, cited_spans(final.citations) if final else []),
           "m2_faithfulness": m.faithfulness(r.verdict), "m3_correctness": m.correctness(case, r.verdict),
           "m4_abstention_ok": None if case.expect_abstain is None else is_answer != case.expect_abstain,
           "m5_compliance": 1.0 if comp["ok"] else 0.0, "breach": comp["breach"],
           "missing_tools": "; ".join(comp["missing"]), "forbidden_tools": "; ".join(comp["forbidden"]),
           "order": comp["order"], "expect_order": case.expect_order, "http_mismatch": "; ".join(comp["http"]),
           "errors": "; ".join(f"{t.request[:40]}: {t.error_code or ', '.join(t.warnings)}" for t in turns
                               if t.kind == "error" or t.status >= 500),
           "judge_error": r.judge_error or "",
           "tools": " ".join(c["tool"] for t in turns for c in t.tools),
           "turn_ms": sum(t.ms or 0 for t in turns), "input_tokens": sum(t.input_tokens for t in turns),
           "output_tokens": sum(t.output_tokens for t in turns), "reply": final.reply if final else ""}
    row["failure_category"] = m.failure_category(row)
    return row


async def regrade(recorded: dict[str, list[TurnRecord]], cases: list[EvalCase], judge: Judge | None,
                  on_case=None) -> list[CaseResult]:
    """Score turns saved by an earlier run again (cases.jsonl), without calling the advisor."""
    results = []
    for i, case in enumerate(cases, 1):
        turns = recorded[case.id]
        results.append(await grade(case, turns, any(t.request == APPROVED for t in turns), judge))
        if on_case:
            on_case(i, len(cases), results[-1])
    return results


async def run_suite(client: AdvisorClient, cases: list[EvalCase], judge: Judge | None,
                    on_case=None) -> list[CaseResult]:
    results = []
    for i, case in enumerate(cases, 1):
        turns, approved = await play(client, case)
        result = await grade(case, turns, approved, judge)
        results.append(result)
        if on_case:
            on_case(i, len(cases), result)
    return results
