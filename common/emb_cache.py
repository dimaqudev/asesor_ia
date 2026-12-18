"""Disk cache of API embeddings, so rebuilding an index or changing only the retrieval side never pays twice.

Key = (model, dims, sha256(prefix + text)); value = the validated, L2-normalised float32 vector as raw bytes.
`dims` is the requested output size, or 0 when the model's native size is used. Hashing the exact string sent
to the API (prefix included) means any change to the text or the prefix convention is a cache miss, never a
stale hit. SQLite in WAL mode lets a build and a retrieval process read the same file concurrently.
"""
from __future__ import annotations

import hashlib
import sqlite3
from pathlib import Path

import numpy as np

from common.paths import ARTIFACTS

DEFAULT_PATH = ARTIFACTS / "emb_cache.sqlite"
_CHUNK = 500  # keys per SELECT; keeps us far below SQLite's bound-parameter limit


def text_key(text: str) -> str:
    """sha256 of the exact string sent to the model (prefix + text)."""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class EmbeddingCache:
    def __init__(self, path: Path | str | None = None):
        self.path = Path(path) if path is not None else DEFAULT_PATH
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS embeddings (model TEXT NOT NULL, dims INTEGER NOT NULL, "
            "text_sha256 TEXT NOT NULL, vector BLOB NOT NULL, PRIMARY KEY (model, dims, text_sha256))")
        self._conn.commit()

    def get_many(self, model: str, dims: int, keys: list[str]) -> dict[str, np.ndarray]:
        found: dict[str, np.ndarray] = {}
        unique = list(dict.fromkeys(keys))
        for i in range(0, len(unique), _CHUNK):
            part = unique[i:i + _CHUNK]
            rows = self._conn.execute(
                f"SELECT text_sha256, vector FROM embeddings WHERE model = ? AND dims = ? "
                f"AND text_sha256 IN ({','.join('?' * len(part))})", (model, dims, *part))
            for key, blob in rows:
                found[key] = np.frombuffer(blob, dtype=np.float32).copy()
        return found

    def put_many(self, model: str, dims: int, items: dict[str, np.ndarray]) -> None:
        with self._conn:
            self._conn.executemany(
                "INSERT OR REPLACE INTO embeddings (model, dims, text_sha256, vector) VALUES (?, ?, ?, ?)",
                [(model, dims, key, np.asarray(vec, dtype=np.float32).tobytes()) for key, vec in items.items()])

    def __len__(self) -> int:
        return self._conn.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0]

    def close(self) -> None:
        self._conn.close()
