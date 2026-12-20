"""Per-turn and per-session state shared by tools, middleware and the validator.

The client is fixed when the session opens and reaches the tools through `TurnContext`, never as a tool argument:
the LLM cannot look up or trade for another client (SPEC-advisor-agent). The context travels in a ContextVar, which
asyncio copies into every task MAF starts for a tool call.

Evidence: each tool registers its sources here and gets ids unique in the whole session (S#: documents, F#: company
filings, M#: market data, P#: policy). Two searches would otherwise both return their own S1, and the validator
could not tell which one an answer cites.
"""
from __future__ import annotations

import re
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import Any

from common.hashing import stable_hash

PREFIXES = ("S", "F", "M", "P")
CITE_RE = re.compile(r"\[([SFMP]\d+)\]")


class Evidence:
    """Session registry of citable sources. Re-registering the same source returns the same id."""

    def __init__(self, items: dict[str, dict] | None = None):
        self.items: dict[str, dict] = dict(items or {})
        self._keys = {stable_hash(v, 16): k for k, v in self.items.items()}

    def add(self, prefix: str, source: dict) -> str:
        if prefix not in PREFIXES:
            raise ValueError(f"unknown citation prefix {prefix!r}")
        key = stable_hash({"p": prefix, **source}, 16)
        if key in self._keys:
            return self._keys[key]
        n = 1 + sum(1 for k in self.items if k.startswith(prefix))
        cid = f"{prefix}{n}"
        self.items[cid] = {"p": prefix, **source}
        self._keys[key] = cid
        return cid

    def get(self, cid: str) -> dict | None:
        return self.items.get(cid)

    def remap(self, obj: Any, citations: list[dict], prefix: str = "F") -> Any:
        """Give a knowledge.db result session-wide ids: register each citation and rename every reference to it."""
        mapping = {}
        for c in citations:
            old = c.get("id")
            src = {k: v for k, v in c.items() if k != "id" and v is not None}
            mapping[old] = self.add(prefix, src)

        def walk(x: Any) -> Any:
            if isinstance(x, dict):
                return {k: walk(v) for k, v in x.items()}
            if isinstance(x, list):
                return [walk(v) for v in x]
            if isinstance(x, str) and x in mapping:
                return mapping[x]
            return x
        return walk(obj)

    def to_dict(self) -> dict:
        return dict(self.items)


@dataclass
class TurnContext:
    trace_id: str
    session_id: str
    client_id: str
    turn: int
    evidence: Evidence
    max_calls: int = 12
    budget_s: float = 90.0
    started: float = field(default_factory=time.monotonic)
    calls: int = 0
    tools_used: list[str] = field(default_factory=list)
    outputs: list[str] = field(default_factory=list)       # what the tools returned, for the numbers check
    doc_searches: int = 0
    doc_evidence: bool = False                             # some search returned fragments above τ
    degraded: set[str] = field(default_factory=set)
    warnings: list[str] = field(default_factory=list)
    order: dict | None = None                              # outcome of an order executed in this turn
    blocked_orders: list[str] = field(default_factory=list)

    @property
    def elapsed(self) -> float:
        return time.monotonic() - self.started


_CURRENT: ContextVar[TurnContext | None] = ContextVar("asesoria_turn", default=None)


def current() -> TurnContext:
    ctx = _CURRENT.get()
    if ctx is None:
        raise RuntimeError("no turn in progress: tools only run inside Advisor.chat/decide")
    return ctx


def set_current(ctx: TurnContext | None):
    return _CURRENT.set(ctx)


def reset_current(token) -> None:
    _CURRENT.reset(token)
