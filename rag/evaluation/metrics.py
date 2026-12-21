"""IR metrics with bootstrap confidence intervals and paired comparisons.

Relevance: a retrieved chunk is relevant to an evidence span when they share the document and overlap by at
least half of the shorter of the two. This is chunking-independent: it works for 400-char and 2000-char
chunks, for short quotes and for whole sections.

Headline metrics (answerable cases, over the top_k chunks the LLM will actually read):
  hit@k            at least one relevant chunk in top_k
  mrr@k            1 / rank of the first relevant chunk (0 if none in top_k)
  ndcg@k           binary-gain nDCG; ideal = min(#relevant chunks in the whole index, k)
  evidence_recall@k  share of the case's evidence items covered (multi-evidence questions need all)
  noanswer_auroc   how well the retrieval confidence separates answerable from unanswerable queries
                   (threshold-free; 0.5 = no signal) — what the "no tengo información suficiente" guard uses
"""
from __future__ import annotations

import math
import random
from collections import defaultdict

import numpy as np

MIN_OVERLAP = 0.5
HEADLINE = ["hit@k", "mrr@k", "ndcg@k", "evidence_recall@k", "noanswer_auroc"]


def overlaps(chunk, span) -> bool:
    doc_id, s, e = span
    if chunk.doc_id != doc_id:
        return False
    inter = min(chunk.end, e) - max(chunk.start, s)
    return inter > 0 and inter >= MIN_OVERLAP * min(chunk.end - chunk.start, e - s)


def relevant_to_case(chunk, case) -> list[int]:
    """Indices of the evidence items this chunk satisfies."""
    return [i for i, ev in enumerate(case.evidence) if any(overlaps(chunk, sp) for sp in ev.spans)]


def score_case(case, hits, candidates, all_chunks_by_doc) -> dict:
    k = len(hits) or 1
    rel_flags = [bool(relevant_to_case(h.chunk, case)) for h in hits]
    covered = {i for h in hits for i in relevant_to_case(h.chunk, case)}
    cand_covered = {i for c in candidates for i in relevant_to_case(c, case)}
    first = next((r for r, f in enumerate(rel_flags, 1) if f), None)
    docs = {sp[0] for ev in case.evidence for sp in ev.spans}
    n_rel_index = sum(1 for d in docs for c in all_chunks_by_doc.get(d, []) if relevant_to_case(c, case))
    dcg = sum(1 / math.log2(r + 1) for r, f in enumerate(rel_flags, 1) if f)
    idcg = sum(1 / math.log2(r + 1) for r in range(1, min(n_rel_index, k) + 1))
    n_ev = len(case.evidence)
    return {
        "hit@1": float(bool(rel_flags and rel_flags[0])),
        "hit@k": float(first is not None),
        "mrr@k": 1 / first if first else 0.0,
        "ndcg@k": dcg / idcg if idcg else 0.0,
        "precision@k": sum(rel_flags) / k,
        "evidence_recall@k": len(covered) / n_ev,
        "candidate_recall": len(cand_covered) / n_ev,   # could a reranker have found it?
        "first_rank": first or 0,
        "n_relevant_in_index": n_rel_index,
    }


def auroc(pos: list[float], neg: list[float]) -> float:
    """P(score of an answerable query > score of an unanswerable one); ties count 1/2."""
    if not pos or not neg:
        return float("nan")
    wins = sum((p > n) + 0.5 * (p == n) for p in pos for n in neg)
    return wins / (len(pos) * len(neg))


def best_threshold(pos: list[float], neg: list[float]) -> tuple[float, float]:
    """Threshold maximising balanced accuracy (documented, but tuned on dev only)."""
    best = (float("nan"), 0.0)
    for t in sorted(set(pos + neg)):
        tpr = np.mean([p >= t for p in pos])
        tnr = np.mean([n < t for n in neg])
        if (tpr + tnr) / 2 > best[1]:
            best = (t, (tpr + tnr) / 2)
    return best


def bootstrap_ci(values: list[float], n: int = 2000, seed: int = 7) -> tuple[float, float]:
    if not values:
        return (float("nan"), float("nan"))
    rng = random.Random(seed)
    means = sorted(np.mean([values[rng.randrange(len(values))] for _ in values]) for _ in range(n))
    return (float(means[int(0.025 * n)]), float(means[int(0.975 * n) - 1]))


def bootstrap_auroc_ci(pos, neg, n: int = 2000, seed: int = 7) -> tuple[float, float]:
    if not pos or not neg:
        return (float("nan"), float("nan"))
    rng = random.Random(seed)
    vals = sorted(auroc([pos[rng.randrange(len(pos))] for _ in pos], [neg[rng.randrange(len(neg))] for _ in neg])
                  for _ in range(n))
    return (float(vals[int(0.025 * n)]), float(vals[int(0.975 * n) - 1]))


def aggregate(rows: list[dict]) -> dict:
    ans = [r for r in rows if r["answerable"]]
    pos = [r["confidence"] for r in ans]
    neg = [r["confidence"] for r in rows if not r["answerable"]]
    out: dict = {"n_cases": len(rows), "n_answerable": len(ans), "n_unanswerable": len(neg), "metrics": {}}
    for m in ["hit@1", "hit@k", "mrr@k", "ndcg@k", "precision@k", "evidence_recall@k", "candidate_recall"]:
        vals = [r[m] for r in ans]
        lo, hi = bootstrap_ci(vals)
        out["metrics"][m] = {"mean": float(np.mean(vals)), "ci95": [lo, hi]}
    a = auroc(pos, neg)
    lo, hi = bootstrap_auroc_ci(pos, neg)
    t, bacc = best_threshold(pos, neg)
    out["metrics"]["noanswer_auroc"] = {"mean": a, "ci95": [lo, hi]}
    out["abstention"] = {"threshold": t, "balanced_accuracy": bacc}
    lat = [r["latency_ms"] for r in rows]
    out["latency_ms"] = {"p50": float(np.percentile(lat, 50)), "p95": float(np.percentile(lat, 95))}
    strata = defaultdict(list)
    for r in ans:
        strata[r["stratum"]].append(r)
        strata[f"lang={r['lang']}"].append(r)
    out["by_stratum"] = {s: {"n": len(v), "hit@k": float(np.mean([x["hit@k"] for x in v])),
                             "mrr@k": float(np.mean([x["mrr@k"] for x in v])),
                             "evidence_recall@k": float(np.mean([x["evidence_recall@k"] for x in v]))}
                         for s, v in sorted(strata.items())}
    return out


def paired(rows_a: list[dict], rows_b: list[dict], metric: str = "mrr@k") -> dict:
    """b vs a on the same cases: mean difference with bootstrap CI, plus fixed / newly broken cases."""
    a = {r["id"]: r for r in rows_a if r["answerable"]}
    b = {r["id"]: r for r in rows_b if r["answerable"]}
    ids = sorted(set(a) & set(b))
    diffs = [b[i][metric] - a[i][metric] for i in ids]
    lo, hi = bootstrap_ci(diffs)
    return {
        "metric": metric, "n": len(ids), "mean_diff": float(np.mean(diffs)) if diffs else 0.0, "ci95": [lo, hi],
        "fixed": [i for i in ids if a[i]["hit@k"] == 0 and b[i]["hit@k"] == 1],
        "broken": [i for i in ids if a[i]["hit@k"] == 1 and b[i]["hit@k"] == 0],
        "improved_rank": [i for i in ids if b[i][metric] > a[i][metric]],
        "worse_rank": [i for i in ids if b[i][metric] < a[i][metric]],
    }
