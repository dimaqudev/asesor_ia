"""Integrity checks for a built index (SPEC-knowledge-index C5): run after every build, before any experiment.

An index can be "built" and still be wrong in ways no retrieval metric points at directly: chunk offsets that do
not map back to the parsed text (citations and golden spans silently shift), a document that produced no chunks,
a Qdrant collection out of step with chunks.jsonl, unnormalised vectors (cosine scores, and so τ, drift), filings
without the metadata the filters need. Each check has a hard threshold; any failure gives a non-zero exit code.

  counts           n chunks (manifest) = rows in chunks.jsonl = rows in vectors.npy = points in Qdrant
  offsets          parsed[start:end] == text for 100% of chunks (and the index's parse version is the current one)
  coverage         every document of the manifest has >= 1 chunk
  vectors          finite, L2 norm 1 ± 1e-3, dimension = manifest dim = Qdrant vector size
  filing_metadata  10-K / 10-Q / 20-F chunks have non-null ticker, period_end and section_kind
  self_retrieval   (optional, --self-retrieval) each golden-catalog title, used as a query, finds its document
                   in the top 3 for >= 95% of the items; failures are listed

Output: artifacts/indexes/<index_id>/verify.json.
Run:  uv run python -m rag.evaluation.verify <index_id> [--self-retrieval]
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import Counter

import numpy as np

from common.paths import INDEXES, QDRANT
from rag.ingestion.parse import PARSE_VERSION, SEC_FORMS, load_parsed

NORM_TOL = 1e-3
SELF_RETRIEVAL_MIN = 0.95
SELF_RETRIEVAL_TOP = 3
MAX_LISTED = 20  # failures listed per check in verify.json


def _check(name: str, ok: bool, **details) -> dict:
    return {"check": name, "ok": bool(ok), **details}


def load_index(index_id: str) -> tuple[dict, list[dict], np.ndarray]:
    d = INDEXES / index_id
    if not (d / "manifest.json").exists():
        raise FileNotFoundError(f"index {index_id} not found under {INDEXES}")
    manifest = json.loads((d / "manifest.json").read_text(encoding="utf-8"))
    with open(d / "chunks.jsonl", encoding="utf-8") as f:
        chunks = [json.loads(line) for line in f]
    return manifest, chunks, np.load(d / "vectors.npy")


def check_counts(manifest: dict, chunks: list[dict], vectors: np.ndarray, qdrant_points: int | None) -> dict:
    n = {"manifest": manifest["n_chunks"], "chunks_jsonl": len(chunks), "vectors": int(vectors.shape[0]),
         "qdrant": qdrant_points}
    return _check("counts", len(set(n.values())) == 1, counts=n)


def check_offsets(manifest: dict, chunks: list[dict], docs: dict) -> dict:
    bad = [c["chunk_id"] for c in chunks if docs[c["doc_id"]].text[c["start"]:c["end"]] != c["text"]]
    ok_version = manifest.get("parse_version") == PARSE_VERSION
    return _check("offsets", not bad and ok_version, checked=len(chunks), mismatches=len(bad),
                  examples=bad[:MAX_LISTED], parse_version=manifest.get("parse_version"),
                  current_parse_version=PARSE_VERSION)


def check_coverage(manifest: dict, chunks: list[dict]) -> dict:
    per_doc = Counter(c["doc_id"] for c in chunks)
    missing = [d for d in manifest["documents"] if per_doc[d] == 0]
    return _check("coverage", not missing, n_docs=len(manifest["documents"]), docs_without_chunks=missing,
                  chunks_per_doc=dict(sorted(per_doc.items())))


def check_vectors(manifest: dict, vectors: np.ndarray, qdrant_dim: int | None) -> dict:
    finite = bool(np.isfinite(vectors).all())
    norms = np.linalg.norm(vectors, axis=1) if vectors.size else np.zeros(0)
    off = np.flatnonzero(np.abs(norms - 1.0) > NORM_TOL)
    dims = {"manifest": manifest["dim"], "vectors": int(vectors.shape[1]) if vectors.ndim == 2 else None,
            "qdrant": qdrant_dim}
    return _check("vectors", finite and off.size == 0 and len(set(dims.values())) == 1, finite=finite,
                  off_norm=int(off.size), norm_min=float(norms.min()) if norms.size else None,
                  norm_max=float(norms.max()) if norms.size else None, dims=dims)


def check_filing_metadata(chunks: list[dict]) -> dict:
    bad = [c["chunk_id"] for c in chunks if c["meta"].get("doc_type") in SEC_FORMS
           and any(c["meta"].get(k) in (None, "") for k in ("ticker", "period_end", "section_kind"))]
    n = sum(c["meta"].get("doc_type") in SEC_FORMS for c in chunks)
    return _check("filing_metadata", n > 0 and not bad, filing_chunks=n, missing=len(bad), examples=bad[:MAX_LISTED])


def check_self_retrieval(index_id: str, manifest: dict) -> dict:
    from rag.evaluation.catalog import build_catalog
    from rag.retrieval.pipeline import Retriever

    in_index = set(manifest["documents"])
    items = [it for it in build_catalog() if it["doc_id"] in in_index]
    retriever = Retriever(index_id, {"top_k": SELF_RETRIEVAL_TOP, "candidates": SELF_RETRIEVAL_TOP}, tau=None)
    fails = []
    try:
        for it in items:
            query = it.get("section") or it["quote"]
            got = [h.chunk.doc_id for h in retriever.search(query).hits]
            if it["doc_id"] not in got:
                fails.append({"doc_id": it["doc_id"], "kind": it["kind"], "query": query[:120], "got": got})
    finally:
        retriever.close()
    rate = 1 - len(fails) / len(items) if items else 0.0
    return _check("self_retrieval", rate >= SELF_RETRIEVAL_MIN, items=len(items), rate=round(rate, 4),
                  threshold=SELF_RETRIEVAL_MIN, top=SELF_RETRIEVAL_TOP, failures=fails)


def _qdrant_stats(manifest: dict) -> tuple[int | None, int | None, str | None]:
    from qdrant_client import QdrantClient

    from rag.ingestion.pipeline import collection_of

    collection = collection_of(manifest)
    client = QdrantClient(path=str(QDRANT))
    try:
        if not client.collection_exists(collection):
            return None, None, f"Qdrant collection {collection} missing"
        n = client.count(collection, exact=True).count
        vec = client.get_collection(collection).config.params.vectors
        return n, int(vec.size), None
    finally:
        client.close()


def verify(index_id: str, self_retrieval: bool = False) -> dict:
    manifest, chunks, vectors = load_index(index_id)
    qdrant_points, qdrant_dim, qdrant_error = _qdrant_stats(manifest)
    docs = {d: load_parsed(d) for d in sorted({c["doc_id"] for c in chunks})}
    checks = [check_counts(manifest, chunks, vectors, qdrant_points), check_offsets(manifest, chunks, docs),
              check_coverage(manifest, chunks), check_vectors(manifest, vectors, qdrant_dim),
              check_filing_metadata(chunks)]
    if self_retrieval:
        checks.append(check_self_retrieval(index_id, manifest))
    report = {"index_id": index_id, "ok": all(c["ok"] for c in checks) and qdrant_error is None,
              "qdrant_error": qdrant_error, "checks": checks}
    (INDEXES / index_id / "verify.json").write_text(json.dumps(report, indent=2, ensure_ascii=False),
                                                    encoding="utf-8")
    return report


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("index_id")
    ap.add_argument("--self-retrieval", action="store_true", help="also run the (slower) catalog self-retrieval")
    args = ap.parse_args()
    report = verify(args.index_id, args.self_retrieval)
    for c in report["checks"]:
        summary = {k: v for k, v in c.items() if k not in ("check", "ok", "chunks_per_doc", "failures", "examples")}
        print(f"  {'OK  ' if c['ok'] else 'FAIL'} {c['check']:<16} {summary}")
        for f in c.get("failures", [])[:MAX_LISTED]:
            print(f"         miss {f['doc_id']} | {f['query'][:80]} -> {f['got']}")
    if report["qdrant_error"]:
        print(f"  FAIL qdrant: {report['qdrant_error']}")
    print(f"{index_id_status(report)} -> {INDEXES / args.index_id / 'verify.json'}")
    return 0 if report["ok"] else 1


def index_id_status(report: dict) -> str:
    return f"{report['index_id']}: {'all checks passed' if report['ok'] else 'VERIFY FAILED'}"


if __name__ == "__main__":
    sys.exit(main())
