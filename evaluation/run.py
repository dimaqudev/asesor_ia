"""Run one experiment end to end and track it MLflow-style.

  experiments/<EXP>/config.yaml        hypothesis + ingestion + retrieval config (the only thing you edit)
  experiments/<EXP>/results/<split>/   metrics.json, per_query.csv, retrievals.jsonl, comparison.json
  mlflow.db                            same run in MLflow (params, metrics, tags, artifacts) -> `mlflow ui`
  experiments/LEADERBOARD.md           regenerated after every run

Run:  uv run python -m evaluation.run experiments/EXP-001_baseline [--split dev|test]
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import re
from collections import defaultdict
from pathlib import Path

os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")

import yaml

from common.paths import EXPERIMENTS, ROOT
from evaluation.golden import load_golden
from evaluation.metrics import HEADLINE, aggregate, overlaps, paired, score_case
from ingestion.pipeline import build_index
from retrieval.pipeline import Retriever

MLFLOW_URI = f"sqlite:///{(ROOT / 'mlflow.db').as_posix()}"
MLFLOW_EXPERIMENT = "asesoria-retrieval"


def run(exp_dir: Path, split: str) -> dict:
    cfg = yaml.safe_load((exp_dir / "config.yaml").read_text(encoding="utf-8"))
    index_id = build_index(cfg["ingestion"])
    retriever = Retriever(index_id, cfg.get("retrieval"))
    cases = load_golden(str(ROOT / cfg["golden"]), split)
    by_doc = defaultdict(list)
    for c in retriever.index.chunks:
        by_doc[c.doc_id].append(c)
    id2chunk = {c.chunk_id: c for c in retriever.index.chunks}

    rows, traces = [], []
    try:
        for case in cases:
            res = retriever.search(case.q)
            cands = [id2chunk[i] for i in res.trace["candidates"]]
            m = score_case(case, res.hits, cands, by_doc) if case.answerable else {}
            rows.append({"id": case.id, "stratum": case.stratum, "lang": case.lang, "group": case.group,
                         "answerable": case.answerable, "confidence": res.confidence,
                         "latency_ms": res.trace["latency_ms"], **m, "q": case.q})
            traces.append({"id": case.id, "q": case.q, "trace": {k: v for k, v in res.trace.items()
                                                                if k != "candidates"},
                           "hits": [{"rank": h.rank, "score": round(h.score, 4), "chunk_id": h.chunk.chunk_id,
                                     "doc_id": h.chunk.doc_id, "section": " › ".join(h.chunk.section_path)[:160],
                                     "relevant": case.answerable and any(
                                         overlaps(h.chunk, sp) for ev in case.evidence for sp in ev.spans)}
                                    for h in res.hits],
                           "expected": [e.label for e in case.evidence]})
    finally:
        retriever.close()

    agg = aggregate(rows)
    agg.update({"experiment": cfg["id"], "name": cfg["name"], "split": split, "index_id": index_id,
                "index": {k: retriever.index.manifest[k] for k in ("n_chunks", "chunk_chars", "timings_s",
                                                                    "embedding_model")},
                "golden": cfg["golden"], "top_k": retriever.cfg["top_k"]})

    out = exp_dir / "results" / split
    out.mkdir(parents=True, exist_ok=True)
    comparison = None
    if cfg.get("parent"):
        parent_rows = _load_rows(EXPERIMENTS / cfg["parent"] / "results" / split / "per_query.csv")
        if parent_rows:
            comparison = {"parent": cfg["parent"], "mrr@k": paired(parent_rows, rows, "mrr@k"),
                          "hit@k": paired(parent_rows, rows, "hit@k"),
                          "evidence_recall@k": paired(parent_rows, rows, "evidence_recall@k")}
            (out / "comparison.json").write_text(json.dumps(comparison, indent=2), encoding="utf-8")
            agg["vs_parent"] = {"parent": cfg["parent"], "mrr_diff": comparison["mrr@k"]["mean_diff"],
                                "mrr_diff_ci95": comparison["mrr@k"]["ci95"],
                                "fixed": comparison["hit@k"]["fixed"], "broken": comparison["hit@k"]["broken"]}

    (out / "metrics.json").write_text(json.dumps(agg, indent=2, ensure_ascii=False), encoding="utf-8")
    _write_rows(out / "per_query.csv", rows)
    with open(out / "retrievals.jsonl", "w", encoding="utf-8") as f:
        for t in traces:
            f.write(json.dumps(t, ensure_ascii=False) + "\n")

    _log_mlflow(cfg, exp_dir, out, agg, split, index_id)
    write_leaderboard()
    return agg


# ------------------------------------------------------------------ persistence helpers
def _write_rows(path: Path, rows: list[dict]) -> None:
    keys = list(dict.fromkeys(k for r in rows for k in r))
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)


def _load_rows(path: Path) -> list[dict]:
    if not path.exists():
        return []
    rows = []
    with open(path, encoding="utf-8") as f:
        for r in csv.DictReader(f):
            r["answerable"] = r["answerable"] == "True"
            for k, v in r.items():
                if k not in ("id", "q", "stratum", "lang", "group", "answerable") and v != "":
                    r[k] = float(v)
            rows.append(r)
    return rows


def _flatten(d: dict, prefix: str = "") -> dict:
    out = {}
    for k, v in d.items():
        key = f"{prefix}{k}"
        out.update(_flatten(v, key + ".") if isinstance(v, dict) else {key: v})
    return out


def _mlflow_name(metric: str) -> str:
    return re.sub(r"[^\w\-\. /]", "_", metric.replace("@", "_at_"))


def _log_mlflow(cfg, exp_dir, out, agg, split, index_id) -> None:
    import mlflow
    mlflow.set_tracking_uri(MLFLOW_URI)
    mlflow.set_experiment(MLFLOW_EXPERIMENT)
    with mlflow.start_run(run_name=f"{cfg['id']}-{cfg['name']}-{split}"):
        mlflow.log_params(_flatten({"ingestion": cfg["ingestion"], "retrieval": cfg.get("retrieval") or {}}))
        mlflow.set_tags({"experiment_id": cfg["id"], "parent": cfg.get("parent") or "", "split": split,
                         "index_id": index_id, "golden": cfg["golden"],
                         "hypothesis": cfg.get("hypothesis", "")[:5000]})
        metrics = {_mlflow_name(m): v["mean"] for m, v in agg["metrics"].items() if v["mean"] == v["mean"]}
        metrics.update({"latency_p50_ms": agg["latency_ms"]["p50"], "latency_p95_ms": agg["latency_ms"]["p95"],
                        "n_chunks": agg["index"]["n_chunks"], "embed_seconds": agg["index"]["timings_s"]["embed"]})
        mlflow.log_metrics(metrics)
        mlflow.log_artifact(str(exp_dir / "config.yaml"))
        mlflow.log_artifacts(str(out), artifact_path=f"results/{split}")


def write_leaderboard() -> None:
    lines = ["# Leaderboard — retrieval experiments", "",
             "Generated by `evaluation.run`. Metrics on answerable cases over the top-k chunks the LLM reads "
             "(k=8); `noanswer_auroc` over answerable vs unanswerable. 95% bootstrap CI in brackets. "
             "Decide on **dev**; **test** is looked at once, at the end.", ""]
    for split in ("dev", "test"):
        rows = []
        for mf in sorted(EXPERIMENTS.glob(f"*/results/{split}/metrics.json")):
            m = json.loads(mf.read_text(encoding="utf-8"))
            notes = mf.parent.parent.parent / "NOTES.md"
            decision = ""
            if notes.exists():
                hit = re.search(r"^\*\*Decision:\*\*\s*(.+)$", notes.read_text(encoding="utf-8"), re.M)
                decision = hit.group(1).strip() if hit else ""
            cell = lambda k: f"{m['metrics'][k]['mean']:.3f}"  # noqa: E731
            vs = m.get("vs_parent")
            delta = (f"{vs['mrr_diff']:+.3f} [{vs['mrr_diff_ci95'][0]:+.2f}, {vs['mrr_diff_ci95'][1]:+.2f}] "
                     f"(+{len(vs['fixed'])}/-{len(vs['broken'])})") if vs else "—"
            rows.append(f"| {m['experiment']} | {m['name']} | {m['index']['n_chunks']} | "
                        + " | ".join(cell(k) for k in HEADLINE)
                        + f" | {m['latency_ms']['p50']:.0f} | {delta} | {decision} |")
        if rows:
            lines += [f"## {split} split", "",
                      "| Exp | Name | Chunks | Hit@8 | MRR@8 | nDCG@8 | EvidRecall@8 | NoAns AUROC | p50 ms "
                      "| ΔMRR vs parent [CI] (fixed/broken) | Decision |",
                      "|---|---|---|---|---|---|---|---|---|---|---|", *rows, ""]
    (EXPERIMENTS / "LEADERBOARD.md").write_text("\n".join(lines), encoding="utf-8")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("experiment")
    ap.add_argument("--split", default="dev", choices=["dev", "test", "all"])
    args = ap.parse_args()
    exp_dir = Path(args.experiment)
    agg = run(exp_dir if exp_dir.is_absolute() else ROOT / exp_dir, args.split)
    print(f"\n== {agg['experiment']} {agg['name']} [{args.split}] n={agg['n_cases']} chunks={agg['index']['n_chunks']}")
    for k in ["hit@1"] + HEADLINE + ["precision@k", "candidate_recall"]:
        v = agg["metrics"][k]
        print(f"  {k:<20} {v['mean']:.3f}  [{v['ci95'][0]:.3f}, {v['ci95'][1]:.3f}]")
    print(f"  latency p50/p95     {agg['latency_ms']['p50']:.0f} / {agg['latency_ms']['p95']:.0f} ms")
    for s, v in agg["by_stratum"].items():
        print(f"    {s:<14} n={v['n']:<3} hit@k={v['hit@k']:.2f} mrr={v['mrr@k']:.2f} evrec={v['evidence_recall@k']:.2f}")
    if "vs_parent" in agg:
        vp = agg["vs_parent"]
        print(f"  vs {vp['parent']}: ΔMRR {vp['mrr_diff']:+.3f} CI{[round(x, 3) for x in vp['mrr_diff_ci95']]} "
              f"fixed={vp['fixed']} broken={vp['broken']}")


if __name__ == "__main__":
    main()
