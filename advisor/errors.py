"""What a tool returns when it cannot answer. Tools never raise to the LLM (CONVENTIONS): an exception would reach the
model as an opaque framework error, while a ToolError says, in Spanish, what failed and whether retrying can help."""
from __future__ import annotations

from typing import Literal

from pydantic import BaseModel


class ToolError(BaseModel):
    status: Literal["error"] = "error"
    code: str                 # unknown_ticker | no_data | invalid_argument | market_unavailable | ...
    message: str              # Spanish, actionable for the LLM
    retryable: bool = False


def tool_error(code: str, message: str, retryable: bool = False) -> dict:
    return ToolError(code=code, message=message, retryable=retryable).model_dump()
