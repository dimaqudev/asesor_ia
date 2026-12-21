"""Ingestion entry point: parsed docs -> chunks -> embeddings -> versioned index.

An index version is identified by a hash of (parse version, chunk version, document hashes, ingestion config).
Building the same config twice is a no-op; a new config gets a new folder + Qdrant collection, so experiments never
overwrite each other and rolling back is just pointing at an older index id.

The build is atomic (KI-2): everything is written into a hidden temporary folder and a fresh Qdrant collection,
and only the final rename publishes the index. If embedding (e.g. the OpenAI API) or anything else fails midway,
the temporary folder and the new collection are removed, so there is never a half-built index directory to
mistake for a real one. API embeddings already paid for stay in the embedding cache, so the retry is cheap.

Output contract (the ONLY thing retrieval reads):
  artifacts/indexes/<index_id>/manifest.json   config, model, counts, timings, embedding cost
  artifacts/indexes/<index_id>/chunks.jsonl    one chunk per line (text, offsets, header, metadata)
  artifacts/indexes/<index_id>/vectors.npy     float32 [n_chunks, dim], L2-normalised, same order
  artifacts/qdrant/  collection manifest["qdrant_collection"]   same vectors + payload, for filtered ANN search
                     (indexes built before atomic builds use the index id as collection name)

`exclude_docs` (optional, ingestion config) pins an experiment to a corpus subset: EXP-001/EXP-002 were measured
on corpus v1, i.e. without the BAP 20-F that corpus v2 added, so their configs exclude it.

Run:  uv run python -m rag.ingestion.pipeline rag/experiments/EXP-001_baseline/config.yaml [--force]
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
from dataclasses import asdict
from pathlib import Path

import numpy as np
import yaml

from common import emb_cache
from common.embeddings import API_PROVIDERS, Embedder, parse_model_name
from common.hashing import point_uuid, stable_hash
from common.paths import INDEXES, QDRANT
from rag.ingestion.chunking import CHUNK_VERSION, chunk_document
from rag.ingestion.parse import PARSE_VERSION, load_all_parsed

INGESTION_KEYS = ("chunker", "chunk_size", "overlap", "min_section_chars", "contextual_header", "embedding_model",
                  "exclude_docs")
PAYLOAD_KEYWORDS = ("doc_id", "ticker", "doc_type", "period_end", "language", "section_kind")


def ingestion_config(cfg: dict) -> dict:
    """The ingestion keys that define an index (hashed into its id and recorded in its manifest)."""
    out = {k: cfg.get(k) for k in INGESTION_KEYS}
    if out["exclude_docs"] is not None:
        out["exclude_docs"] = sorted(out["exclude_docs"])
    return out


def select_docs(cfg: dict, docs: list) -> list:
    """Apply `exclude_docs`; an unknown doc id is a config error, not something to ignore silently."""
    exclude = set(cfg.get("exclude_docs") or [])
    unknown = exclude - {d.doc_id for d in docs}
    if unknown:
        raise ValueError(f"exclude_docs names documents not in the parsed corpus: {sorted(unknown)}")
    return [d for d in docs if d.doc_id not in exclude]


def index_id_for(cfg: dict, docs) -> str:
    key = {"parse": PARSE_VERSION, "chunk_version": CHUNK_VERSION,
           "docs": sorted(d.meta["sha256"][:16] for d in docs),
           "cfg": ingestion_config(cfg)}
    return f"idx_{stable_hash(key)}"


def collection_of(manifest: dict) -> str:
    return manifest.get("qdrant_collection") or manifest["index_id"]


def build_index(cfg: dict, force: bool = False) -> str:
    docs = select_docs(cfg, load_all_parsed())
    index_id = index_id_for(cfg, docs)
    out = INDEXES / index_id
    if (out / "manifest.json").exists() and not force:
        print(f"[ingestion] reuse {index_id}")
        return index_id

    INDEXES.mkdir(parents=True, exist_ok=True)
    tmp = Path(tempfile.mkdtemp(prefix=f".tmp-{index_id}-", dir=INDEXES))
    collection = f"{index_id}-{tmp.name.rsplit('-', 1)[-1]}"   # unique per build: never clobbers a live one
    collection_started = False
    try:
        t0 = time.perf_counter()
        chunks = [c for d in docs for c in chunk_document(d, cfg)]
        t_chunk = time.perf_counter() - t0
        print(f"[ingestion] {index_id}: {len(chunks)} chunks from {len(docs)} docs ({t_chunk:.1f}s)")

        t0 = time.perf_counter()
        vectors, stats = _embed(cfg["embedding_model"], [c.embed_text for c in chunks])
        t_embed = time.perf_counter() - t0
        print(f"[ingestion] embedded with {cfg['embedding_model']} dim={vectors.shape[1]} ({t_embed:.1f}s) "
              f"api_calls={stats['api_calls']} cache_hits={stats['cache_hits']} usd={stats['usd_estimate']}")

        np.save(tmp / "vectors.npy", vectors)
        with open(tmp / "chunks.jsonl", "w", encoding="utf-8") as f:
            for c in chunks:
                f.write(json.dumps(asdict(c), ensure_ascii=False) + "\n")
        t0 = time.perf_counter()
        collection_started = True
        _write_qdrant(collection, chunks, vectors)
        t_qdrant = time.perf_counter() - t0

        lengths = [len(c.text) for c in chunks]
        manifest = {
            "index_id": index_id, "parse_version": PARSE_VERSION, "chunk_version": CHUNK_VERSION,
            "config": ingestion_config(cfg),
            "embedding_model": cfg["embedding_model"], "dim": int(vectors.shape[1]),
            "embedding_provider": stats["provider"], "tokens": stats["tokens"],
            "tokens_estimated": stats.get("tokens_estimated", False),
            "usd_estimate": stats["usd_estimate"], "cache_hits": stats["cache_hits"], "api_calls": stats["api_calls"],
            "qdrant_collection": collection,
            "n_docs": len(docs), "n_chunks": len(chunks),
            "chunk_chars": {"mean": float(np.mean(lengths)), "p50": float(np.median(lengths)),
                            "max": int(np.max(lengths))},
            "timings_s": {"chunk": round(t_chunk, 2), "embed": round(t_embed, 2), "qdrant": round(t_qdrant, 2)},
            "built_at": time.strftime("%Y-%m-%dT%H:%M:%S"),
            "documents": [d.doc_id for d in docs],
        }
        (tmp / "manifest.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
        _publish(tmp, out)
    except BaseException:
        shutil.rmtree(tmp, ignore_errors=True)
        if collection_started:
            _drop_collection(collection)
        raise
    return index_id


def _embed(model_name: str, texts: list[str]) -> tuple[np.ndarray, dict]:
    cache = emb_cache.EmbeddingCache() if parse_model_name(model_name)[0] in API_PROVIDERS else None
    try:
        emb = Embedder(model_name, cache=cache)
        vectors = emb.embed_passages(texts)
        return vectors, emb.stats
    finally:
        if cache is not None:
            cache.close()


def _publish(tmp: Path, out: Path) -> None:
    """Swap the finished temporary folder in; a forced rebuild retires the previous version only afterwards."""
    old_collection, retired = None, None
    if out.exists():
        if (out / "manifest.json").exists():
            old_collection = collection_of(json.loads((out / "manifest.json").read_text(encoding="utf-8")))
        retired = out.with_name(f".old-{out.name}-{time.time_ns()}")
        out.rename(retired)
    tmp.rename(out)
    if retired is not None:
        shutil.rmtree(retired, ignore_errors=True)
    if old_collection:
        _drop_collection(old_collection)


def _drop_collection(collection: str) -> None:
    from qdrant_client import QdrantClient

    try:
        client = QdrantClient(path=str(QDRANT))
    except Exception as e:  # noqa: BLE001 - cleanup must not mask the original error
        print(f"[ingestion] could not open Qdrant to drop {collection}: {e}")
        return
    try:
        if client.collection_exists(collection):
            client.delete_collection(collection)
    finally:
        client.close()


def _write_qdrant(collection: str, chunks, vectors: np.ndarray) -> None:
    from qdrant_client import QdrantClient, models

    client = QdrantClient(path=str(QDRANT))
    try:
        if client.collection_exists(collection):
            client.delete_collection(collection)
        client.create_collection(collection, vectors_config=models.VectorParams(
            size=vectors.shape[1], distance=models.Distance.COSINE))
        for keyword in PAYLOAD_KEYWORDS:
            client.create_payload_index(collection, keyword, models.PayloadSchemaType.KEYWORD)
        batch = 256
        for i in range(0, len(chunks), batch):
            client.upsert(collection, points=[
                models.PointStruct(id=point_uuid(c.chunk_id), vector=vectors[i + j].tolist(),
                                   payload={"idx": i + j, "chunk_id": c.chunk_id, "doc_id": c.doc_id, **c.meta})
                for j, c in enumerate(chunks[i:i + batch])])
    finally:
        client.close()


if __name__ == "__main__":
    exp_cfg = yaml.safe_load(open(sys.argv[1], encoding="utf-8"))
    print(build_index(exp_cfg["ingestion"], force="--force" in sys.argv))
