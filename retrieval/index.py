"""Read-only view of an index version produced by ingestion (chunks.jsonl + vectors + Qdrant collection)."""
from __future__ import annotations

import json
from dataclasses import dataclass
from functools import cached_property

import numpy as np

from common.paths import INDEXES, QDRANT


@dataclass
class IndexedChunk:
    idx: int
    chunk_id: str
    doc_id: str
    start: int
    end: int
    text: str
    header: str
    embed_text: str
    section_path: list[str]
    page: int | None
    meta: dict


class IndexView:
    def __init__(self, index_id: str):
        self.index_id = index_id
        self.dir = INDEXES / index_id
        if not (self.dir / "manifest.json").exists():
            raise FileNotFoundError(f"index {index_id} not built; run ingestion first")
        self.manifest = json.loads((self.dir / "manifest.json").read_text(encoding="utf-8"))
        # atomic builds name the collection per build; older indexes used the index id
        self.collection = self.manifest.get("qdrant_collection") or index_id
        with open(self.dir / "chunks.jsonl", encoding="utf-8") as f:
            self.chunks = [IndexedChunk(idx=i, **json.loads(line)) for i, line in enumerate(f)]

    @cached_property
    def vectors(self) -> np.ndarray:
        return np.load(self.dir / "vectors.npy")

    @cached_property
    def qdrant(self):
        from qdrant_client import QdrantClient
        return QdrantClient(path=str(QDRANT))

    def close(self) -> None:
        if "qdrant" in self.__dict__:
            self.qdrant.close()
