import hashlib
import json
import uuid


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def stable_hash(obj, n: int = 12) -> str:
    """Deterministic short hash of a JSON-serialisable config (key order independent)."""
    payload = json.dumps(obj, sort_keys=True, ensure_ascii=True, default=str).encode()
    return hashlib.sha256(payload).hexdigest()[:n]


def point_uuid(chunk_id: str) -> str:
    """Qdrant needs UUID/int ids: derive one deterministically from the chunk id."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, chunk_id))
