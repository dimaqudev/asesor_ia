"""Mask secrets before anything is stored or traced: the tool log in ops.db and the LangSmith spans use the same
rule, so a key that reaches a tool's arguments or result never leaves the process in clear."""
from __future__ import annotations

import json
import re
from typing import Any

REDACTED = "[REDACTED]"
SECRET_KEY = re.compile(r"[_-](key|secret)$|^authorization$", re.IGNORECASE)   # *_KEY, *_SECRET, Authorization


def redact(value: Any) -> Any:
    """Copy of `value` with secret-looking keys masked, at any depth. JSON text (MCP results often are) is parsed,
    redacted and re-serialized, so a key cannot hide inside a string."""
    if isinstance(value, dict):
        return {k: REDACTED if isinstance(k, str) and SECRET_KEY.search(k) else redact(v) for k, v in value.items()}
    if isinstance(value, list | tuple):
        return [redact(v) for v in value]
    if isinstance(value, str) and value.lstrip()[:1] in ("{", "["):
        try:
            parsed = json.loads(value)
        except ValueError:
            return value
        cleaned = redact(parsed)
        return value if cleaned == parsed else json.dumps(cleaned, ensure_ascii=False)
    return value
