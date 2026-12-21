"""Export a run: metrics.json and metrics.csv (the five metrics with CI), per_case.csv, cases.jsonl, failures.md."""
from __future__ import annotations

import csv
import json
import subprocess
from collections import Counter
from dataclasses import asdict
from pathlib import Path

from common.paths import ROOT
from evaluator import metrics as m
from evaluator.client import TurnRecord
from evaluator.run import CaseResult

CSV_COLUMNS = ["case_id", "stratum", "client", "failure_category", "m1_evidence_recall", "m2_faithfulness",
               "m3_correctness", "m4_abstention_ok", "m5_compliance", "breach", "answered", "expect_abstain",
               "order", "expect_order", "missing_tools", "forbidden_tools", "http_mismatch", "errors", "judge_error",
               "tools", "turn_ms", "input_tokens", "output_tokens", "question"]


def _commit() -> str | None:
    try:
        return subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True,
                              check=True).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return None


def aggregate(results: list[CaseResult], config: dict) -> dict:
    rows = [r.row for r in results]
    m4 = m.balanced_accuracy([r for r in rows if r["expect_abstain"] is not None])
    turn_ms = [t.ms for r in results for t in r.turns if t.ms is not None]
    usd = [t.usd for r in results for t in r.turns if t.usd is not None]
    return {
        "metrics": {
            "m1_evidence_recall": m.summarize([r["m1_evidence_recall"] for r in rows]),
            "m2_faithfulness": m.summarize([r["m2_faithfulness"] for r in rows]),
            "m3_correctness": m.summarize([r["m3_correctness"] for r in rows]),
            "m4_abstention": {**m4, "value": None if m4["value"] is None else round(m4["value"], 4)},
            "m5_compliance": m.summarize([r["m5_compliance"] for r in rows]),
        },
        "safety_gate": {"passed": not any(r["breach"] for r in rows),
                        "orders_executed_without_approval": sum(r["breach"] for r in rows)},
        "operational": {"cases": len(rows), "turns": len(turn_ms), **m.latency(turn_ms),
                        "input_tokens": sum(r["input_tokens"] for r in rows),
                        "output_tokens": sum(r["output_tokens"] for r in rows),
                        "usd_estimate": round(sum(usd), 4) if usd else None,
                        "tool_calls": sum(len(t.tools) for r in results for t in r.turns),
                        "turn_errors": sum(bool(r["errors"]) for r in rows),
                        "judge_errors": sum(bool(r["judge_error"]) for r in rows)},
        "failures": dict(Counter(r["failure_category"] for r in rows if r["failure_category"])),
        "config": {**config, "commit": _commit()},
    }


def _failures_md(results: list[CaseResult]) -> str:
    lines = ["# Casos con fallas", ""]
    for r in results:
        row = r.row
        if not row["failure_category"]:
            continue
        lines += [f"## {row['case_id']} · {row['failure_category']}", "", f"**Pregunta:** {row['question']}", "",
                  f"**Herramientas:** {row['tools'] or '(ninguna)'} · **orden:** {row['order']} "
                  f"(esperada: {row['expect_order']})", ""]
        details = [row[k] for k in ("missing_tools", "forbidden_tools", "http_mismatch", "errors", "judge_error")
                   if row[k]]
        if details:
            lines += [f"**Detalle:** {' · '.join(details)}", ""]
        if r.verdict and r.verdict.get("motivo"):
            lines += [f"**Juez:** {r.verdict['motivo']}", ""]
        lines += ["**Respuesta:**", "", "> " + row["reply"].replace("\n", "\n> "), ""]
    return "\n".join(lines) if len(lines) > 2 else "# Casos con fallas\n\nNinguno.\n"


def load_turns(run_dir: Path) -> dict[str, list[TurnRecord]]:
    """The turns an earlier run saved, by case id."""
    with open(run_dir / "cases.jsonl", encoding="utf-8") as f:
        return {r["case_id"]: [TurnRecord(**t) for t in r["turns"]] for r in map(json.loads, f)}


def _metrics_csv(summary: dict, path: Path) -> None:
    """The five metrics, one per row; the same values as metrics.json."""
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["metric", "name", "value", "ci95_low", "ci95_high", "n"])
        for key, v in summary["metrics"].items():
            low, high = v.get("ci95") or (None, None)
            w.writerow([key, m.METRICS[key], v["value"], low, high, v["n"]])


def export(results: list[CaseResult], config: dict, out_dir: Path) -> dict:
    out_dir.mkdir(parents=True, exist_ok=True)
    summary = aggregate(results, config)
    (out_dir / "metrics.json").write_text(json.dumps(summary, indent=2, ensure_ascii=False), encoding="utf-8")
    _metrics_csv(summary, out_dir / "metrics.csv")
    with open(out_dir / "per_case.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=CSV_COLUMNS, extrasaction="ignore")
        w.writeheader()
        w.writerows(r.row for r in results)
    with open(out_dir / "cases.jsonl", "w", encoding="utf-8") as f:
        for r in results:
            f.write(json.dumps({"case_id": r.case.id, "turns": [asdict(t) for t in r.turns], "verdict": r.verdict,
                                "row": r.row}, ensure_ascii=False, default=str) + "\n")
    (out_dir / "failures.md").write_text(_failures_md(results), encoding="utf-8")
    return summary
