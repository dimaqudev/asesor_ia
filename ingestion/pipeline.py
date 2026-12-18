"""Ingestion entry point: parsed docs -> chunks -> embeddings -> versioned index.

An index version is identified by a hash of (parse version, chunk version, document hashes, ingestion config).
Building the same config twice is a no-op; a new config gets a new folder + Qdrant collection, so experiments never
overwrite each other and rolling back is just pointing at an older index id.

Output contract (the ONLY thing retrieval reads):
  artifacts/indexes/<index_id>/manifest.json   config, model, counts, timings
  artifacts/indexes/<index_id>/chunks.jsonl    one chunk per line (text, offsets, header, metadata)
  artifacts/indexes/<index_id>/vectors.npy     float32 [n_chunks, dim], L2-normalised, same order
  artifacts/qdrant/  collection <index_id>     same vectors + payload, for filtered ANN search

Run:  uv run python -m ingestion.pipeline experiments/EXP-001_baseline/config.yaml
"""
from __future__ import annotations

import json
import sys
import time
from dataclasses import asdict

import numpy as np
import yaml

from common.embeddings import Embedder
from common.hashing import point_uuid, stable_hash
from common.paths import INDEXES, PARSED, QDRANT
from ingestion.chunking import CHUNK_VERSION, chunk_document
from ingestion.parse import PARSE_VERSION, load_all_parsed

INGESTION_KEYS = ("chunker", "chunk_size", "overlap", "min_section_chars", "contextual_header", "embedding_model")


def index_id_for(cfg: dict, docs) -> str:
    key = {"parse": PARSE_VERSION, "chunk_version": CHUNK_VERSION,
           "docs": sorted(d.meta["sha256"][:16] for d in docs),
           "cfg": {k: cfg.get(k) for k in INGESTION_KEYS}}
    return f"idx_{stable_hash(key)}"


def build_index(cfg: dict, force: bool = False) -> str:
    docs = load_all_parsed()
    index_id = index_id_for(cfg, docs)
    out = INDEXES / index_id
    if (out / "manifest.json").exists() and not force:
        print(f"[ingestion] reuse {index_id}")
        return index_id
    out.mkdir(parents=True, exist_ok=True)

    t0 = time.perf_counter()
    chunks = [c for d in docs for c in chunk_document(d, cfg)]
    t_chunk = time.perf_counter() - t0
    print(f"[ingestion] {index_id}: {len(chunks)} chunks from {len(docs)} docs ({t_chunk:.1f}s)")

    t0 = time.perf_counter()
    emb = Embedder(cfg["embedding_model"])
    vectors = emb.embed_passages([c.embed_text for c in chunks])
    t_embed = time.perf_counter() - t0
    print(f"[ingestion] embedded with {cfg['embedding_model']} dim={vectors.shape[1]} ({t_embed:.1f}s)")

    np.save(out / "vectors.npy", vectors)
    with open(out / "chunks.jsonl", "w", encoding="utf-8") as f:
        for c in chunks:
            f.write(json.dumps(asdict(c), ensure_ascii=False) + "\n")
    _write_qdrant(index_id, chunks, vectors)

    lengths = [len(c.text) for c in chunks]
    manifest = {
        "index_id": index_id, "parse_version": PARSE_VERSION, "chunk_version": CHUNK_VERSION,
        "config": {k: cfg.get(k) for k in INGESTION_KEYS},
        "embedding_model": cfg["embedding_model"], "dim": int(vectors.shape[1]),
        "n_docs": len(docs), "n_chunks": len(chunks),
        "chunk_chars": {"mean": float(np.mean(lengths)), "p50": float(np.median(lengths)),
                        "max": int(np.max(lengths))},
        "timings_s": {"chunk": round(t_chunk, 2), "embed": round(t_embed, 2)},
        "built_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
        "documents": json.loads((PARSED / "manifest.json").read_text(encoding="utf-8"))["documents"],
    }
    (out / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return index_id


def _write_qdrant(index_id: str, chunks, vectors: np.ndarray) -> None:
    from qdrant_client import QdrantClient, models

    client = QdrantClient(path=str(QDRANT))
    try:
        if client.collection_exists(index_id):
            client.delete_collection(index_id)
        client.create_collection(index_id, vectors_config=models.VectorParams(
            size=vectors.shape[1], distance=models.Distance.COSINE))
        for keyword in ("doc_id", "ticker", "doc_type", "period_end", "language", "section_kind"):
            client.create_payload_index(index_id, keyword, models.PayloadSchemaType.KEYWORD)
        batch = 256
        for i in range(0, len(chunks), batch):
            client.upsert(index_id, points=[
                models.PointStruct(id=point_uuid(c.chunk_id), vector=vectors[i + j].tolist(),
                                   payload={"idx": i + j, "chunk_id": c.chunk_id, "doc_id": c.doc_id, **c.meta})
                for j, c in enumerate(chunks[i:i + batch])])
    finally:
        client.close()


if __name__ == "__main__":
    exp_cfg = yaml.safe_load(open(sys.argv[1], encoding="utf-8"))
    print(build_index(exp_cfg["ingestion"], force="--force" in sys.argv))
