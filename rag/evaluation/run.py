"""Run one experiment end to end and record it (results are plain files, versioned in git).

  rag/experiments/<EXP>/config.yaml        hypothesis + ingestion + retrieval config (the only thing you edit)
  rag/experiments/<EXP>/results/<split>/   metrics.json, per_query.csv, retrievals.jsonl, comparison.json
  rag/experiments/<EXP>/results/<split>@<golden>/   same files for a run with another golden set (--golden)
  rag/experiments/LEADERBOARD.md           regenerated after every run

Run:  uv run python -m rag.evaluation.run rag/experiments/EXP-001_baseline [--split dev|test]
      [--golden rag/golden/retrieval_v1.yaml]

The parent comparison is only made against a parent run on the same golden set and split: a different question set
would make the paired difference meaningless.
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections import defaultdict
from pathlib import Path

import yaml

from common.paths import EXPERIMENTS, ROOT
from rag.evaluation.golden import load_golden
from rag.evaluation.metrics import HEADLINE, aggregate, overlaps, paired, score_case
from rag.ingestion.pipeline import build_index
from rag.retrieval.pipeline import Retriever


def run(exp_dir: Path, split: str, golden: str | None = None) -> dict:
    cfg = yaml.safe_load((exp_dir / "config.yaml").read_text(encoding="utf-8"))
    golden = golden or cfg["golden"]
    index_id = build_index(cfg["ingestion"])
    retriever = Retriever(index_id, cfg.get("retrieval"), tau=None)   # τ is an output of this run, not an input
    cases = load_golden(str(ROOT / golden), split)
    by_doc = defaultdict(list)
    for c in retriever.index.chunks:
        by_doc[c.doc_id].append(c)
    id2chunk = {c.chunk_id: c for c in retriever.index.chunks}

    rows, traces = [], []
    try:
        for case in cases:
            res = retriever.search(case.q)
            if res.trace["errors"]:     # a degraded run would record BM25 scores as this experiment's results
                raise RuntimeError(f"{case.id}: stage failure during evaluation: {res.trace['errors']}")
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
                "golden": golden, "top_k": retriever.cfg["top_k"]})

    out = exp_dir / "results" / (split if golden == cfg["golden"] else f"{split}@{Path(golden).stem}")
    out.mkdir(parents=True, exist_ok=True)
    comparison = None
    if cfg.get("parent"):
        parent_rows = _parent_rows(EXPERIMENTS / cfg["parent"], split, golden)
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

    write_leaderboard()
    return agg


# ------------------------------------------------------------------ persistence helpers
def _write_rows(path: Path, rows: list[dict]) -> None:
    keys = list(dict.fromkeys(k for r in rows for k in r))
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=keys)
        w.writeheader()
        w.writerows(rows)


def _parent_rows(parent_dir: Path, split: str, golden: str) -> list[dict]:
    for mf in _metric_files(parent_dir, split):
        if json.loads(mf.read_text(encoding="utf-8")).get("golden") == golden:
            return _load_rows(mf.parent / "per_query.csv")
    return []


def _metric_files(exp_dir: Path, split: str) -> list[Path]:
    return sorted([*exp_dir.glob(f"results/{split}/metrics.json"), *exp_dir.glob(f"results/{split}@*/metrics.json")])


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


def write_leaderboard() -> None:
    lines = ["# Leaderboard — retrieval experiments", "",
             "Generated by `rag.evaluation.run`. Metrics on answerable cases over the top-k chunks the LLM "
             "reads (k=8); `noanswer_auroc` over answerable vs unanswerable. 95% bootstrap CI in brackets. "
             "Decide on **dev**; **test** is looked at once, at the end. Only compare rows with the same golden set.",
             ""]
    for split in ("dev", "test"):
        rows = []
        for mf in [mf for exp in sorted(EXPERIMENTS.glob("EXP-*")) for mf in _metric_files(exp, split)]:
            m = json.loads(mf.read_text(encoding="utf-8"))
            notes = mf.parent.parent.parent / "NOTES.md"
            decision = ""
            if notes.exists():
                hit = re.search(r"^\*\*Decision:\*\*\s*(.+)$", notes.read_text(encoding="utf-8"), re.M)
                decision = hit.group(1).strip() if hit else ""
            cell = lambda k, m=m: f"{m['metrics'][k]['mean']:.3f}"  # noqa: E731
            vs = m.get("vs_parent")
            delta = (f"{vs['mrr_diff']:+.3f} [{vs['mrr_diff_ci95'][0]:+.2f}, {vs['mrr_diff_ci95'][1]:+.2f}] "
                     f"(+{len(vs['fixed'])}/-{len(vs['broken'])})") if vs else "—"
            rows.append(f"| {m['experiment']} | {m['name']} | {Path(m['golden']).stem.removeprefix('retrieval_')} "
                        f"| {m['index']['n_chunks']} | "
                        + " | ".join(cell(k) for k in HEADLINE)
                        + f" | {m['latency_ms']['p50']:.0f} | {delta} | {decision} |")
        if rows:
            lines += [f"## {split} split", "",
                      "| Exp | Name | Golden | Chunks | Hit@8 | MRR@8 | nDCG@8 | EvidRecall@8 | NoAns AUROC | p50 ms "
                      "| ΔMRR vs parent [CI] (fixed/broken) | Decision |",
                      "|---|---|---|---|---|---|---|---|---|---|---|---|", *rows, ""]
    (EXPERIMENTS / "LEADERBOARD.md").write_text("\n".join(lines), encoding="utf-8")


def main() -> None:
    sys.stdout.reconfigure(encoding="utf-8")      # the summary prints Δ; a Windows console defaults to cp1252
    ap = argparse.ArgumentParser()
    ap.add_argument("experiment")
    ap.add_argument("--split", default="dev", choices=["dev", "test", "all"])
    ap.add_argument("--golden", help="golden set to use instead of the config's (repo-relative path)")
    args = ap.parse_args()
    exp_dir = Path(args.experiment)
    agg = run(exp_dir if exp_dir.is_absolute() else ROOT / exp_dir, args.split, args.golden)
    print(f"\n== {agg['experiment']} {agg['name']} [{args.split}, {agg['golden']}] n={agg['n_cases']} "
          f"chunks={agg['index']['n_chunks']}")
    for k in ["hit@1"] + HEADLINE + ["precision@k", "candidate_recall"]:
        v = agg["metrics"][k]
        print(f"  {k:<20} {v['mean']:.3f}  [{v['ci95'][0]:.3f}, {v['ci95'][1]:.3f}]")
    print(f"  latency p50/p95     {agg['latency_ms']['p50']:.0f} / {agg['latency_ms']['p95']:.0f} ms")
    for s, v in agg["by_stratum"].items():
        print(f"    {s:<14} n={v['n']:<3} hit@k={v['hit@k']:.2f} mrr={v['mrr@k']:.2f} "
              f"evrec={v['evidence_recall@k']:.2f}")
    if "vs_parent" in agg:
        vp = agg["vs_parent"]
        print(f"  vs {vp['parent']}: ΔMRR {vp['mrr_diff']:+.3f} CI{[round(x, 3) for x in vp['mrr_diff_ci95']]} "
              f"fixed={vp['fixed']} broken={vp['broken']}")


if __name__ == "__main__":
    main()
