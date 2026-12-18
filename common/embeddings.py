"""Embedding wrapper shared by ingestion (passages) and retrieval (queries).

Both sides must encode with the same model and the same prefix convention; the index manifest records the
model name and retrieval builds its encoder from that record, so a mismatch cannot happen silently.
Models run locally through fastembed (ONNX, CPU): no API key, deterministic, zero marginal cost.
"""
from __future__ import annotations

import os
from functools import lru_cache

import numpy as np

# Asymmetric models expect different prefixes for queries and passages.
PREFIXES = {
    "intfloat/multilingual-e5-large": ("query: ", "passage: "),
    "BAAI/bge-small-en-v1.5": ("Represent this sentence for searching relevant passages: ", ""),
    "BAAI/bge-base-en-v1.5": ("Represent this sentence for searching relevant passages: ", ""),
    "nomic-ai/nomic-embed-text-v1.5": ("search_query: ", "search_document: "),
    "google/embeddinggemma-300m": ("task: search result | query: ", "title: none | text: "),
    "Qwen/Qwen3-Embedding-0.6B-Q": ("Instruct: Given a question about investments, retrieve passages that "
                                    "answer it\nQuery: ", ""),
}


@lru_cache(maxsize=4)
def _model(name: str):
    from fastembed import TextEmbedding
    threads = int(os.environ.get("EMBED_THREADS", os.cpu_count() or 4))
    return TextEmbedding(model_name=name, threads=threads)


class Embedder:
    def __init__(self, model_name: str):
        self.model_name = model_name
        self.q_prefix, self.p_prefix = PREFIXES.get(model_name, ("", ""))

    def _embed(self, texts: list[str], batch_size: int = 32) -> np.ndarray:
        vecs = np.array(list(_model(self.model_name).embed(texts, batch_size=batch_size)), dtype=np.float32)
        return vecs / np.clip(np.linalg.norm(vecs, axis=1, keepdims=True), 1e-12, None)

    def embed_passages(self, texts: list[str]) -> np.ndarray:
        return self._embed([self.p_prefix + t for t in texts])

    def embed_queries(self, texts: list[str]) -> np.ndarray:
        return self._embed([self.q_prefix + t for t in texts])
