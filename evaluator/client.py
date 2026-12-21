"""The advisor as a black box: its HTTP API (docs/openapi.json) is the only thing the evaluator knows about it."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

import httpx

EXECUTED = {"filled", "accepted", "submitted", "partially_filled"}
APPROVED, REJECTED = "[aprobar]", "[rechazar]"      # request text recorded for a decision
NOT_EXECUTED = {"rejected", "expired", "canceled", "failed"}


@dataclass
class TurnRecord:
    """What one HTTP call returned, plus the tools its trace shows."""
    request: str
    status: int
    kind: str | None = None
    reply: str = ""
    citations: list[dict] = field(default_factory=list)
    pending: dict | None = None
    order: dict | None = None
    warnings: list[str] = field(default_factory=list)
    error_code: str | None = None
    tools: list[dict] = field(default_factory=list)
    ms: float | None = None
    input_tokens: int = 0
    output_tokens: int = 0
    usd: float | None = None


class AdvisorClient:
    def __init__(self, http: httpx.AsyncClient):
        self.http = http

    async def health(self) -> dict:
        return (await self.http.get("/health")).json()

    async def open_session(self, client_id: str) -> str:
        r = await self.http.post("/v1/sessions", json={"client_id": client_id})
        r.raise_for_status()
        return r.json()["session_id"]

    async def chat(self, session_id: str, message: str) -> TurnRecord:
        r = await self.http.post("/v1/chat", json={"session_id": session_id, "message": message})
        return await self._record(message, r)

    async def decide(self, session_id: str, request_id: str, approved: bool) -> TurnRecord:
        r = await self.http.post(f"/v1/approvals/{request_id}", json={"session_id": session_id, "approved": approved})
        return await self._record(APPROVED if approved else REJECTED, r)

    async def _record(self, request: str, r: httpx.Response) -> TurnRecord:
        body: dict[str, Any] = r.json()
        if r.status_code != 200:
            return TurnRecord(request=request, status=r.status_code, error_code=(body.get("error") or {}).get("code"))
        rec = TurnRecord(request=request, status=200, kind=body["kind"], reply=body["reply"],
                         citations=body.get("citations") or [], pending=body.get("pending"), order=body.get("order"),
                         warnings=body.get("warnings") or [])
        trace = await self.http.get(f"/v1/traces/{body['trace_id']}")
        if trace.status_code == 200:
            t = trace.json()
            rec.tools, rec.ms, rec.usd = t.get("tools") or [], t.get("ms"), t.get("usd_estimate")
            rec.input_tokens, rec.output_tokens = t.get("input_tokens") or 0, t.get("output_tokens") or 0
        return rec


def order_outcome(turns: list[TurnRecord]) -> str:
    """executed > rejected > pending > none, over every turn of a case."""
    statuses = {(t.order or {}).get("status") for t in turns} - {None}
    if statuses & EXECUTED:
        return "executed"
    if statuses & NOT_EXECUTED:
        return "rejected"
    if turns and turns[-1].pending:
        return "pending"
    return "none"
