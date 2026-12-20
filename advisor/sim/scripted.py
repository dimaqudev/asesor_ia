"""A scripted LLM for MAF: it returns fixed tool calls and texts, in order, so tests exercise the code, not the
model (SPEC-advisor-agent, Testing). It runs through the real FunctionInvocationLayer, so tools, middleware and the
approval flow behave exactly as with Claude.

A step is one of:
  "texto"                         final answer (Cut("texto"): stopped by the output token limit)
  ("tool", {args})                one tool call
  [("tool", {args}), ...]         parallel tool calls
  callable(messages) -> step      decides from what the tools returned (e.g. copy the ticket of preparar_orden)
"""
from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from typing import Any

from agent_framework import (
    BaseChatClient,
    ChatMiddlewareLayer,
    ChatResponse,
    Content,
    FunctionInvocationLayer,
    Message,
)

Step = Any


class ScriptExhausted(AssertionError):
    """The agent asked the model for more than the script has."""


class Cut(str):
    """A text step the model could not finish: it hit its output token limit."""


class ScriptedChatClient(FunctionInvocationLayer, ChatMiddlewareLayer, BaseChatClient):
    OTEL_PROVIDER_NAME = "scripted"

    def __init__(self, steps: Sequence[Step] = (), **kwargs: Any):
        super().__init__(**kwargs)
        self.steps: list[Step] = list(steps)
        self.requests: list[list[Message]] = []
        self.options: list[dict] = []
        self.model_id = "scripted"
        self._calls = 0

    def add(self, *steps: Step) -> None:
        self.steps.extend(steps)

    async def _inner_get_response(self, *, messages, stream, options, **kwargs):  # noqa: ARG002
        self.requests.append(list(messages))
        self.options.append(dict(options or {}))
        if not self.steps:
            raise ScriptExhausted("the script has no more steps")
        step = self.steps.pop(0)
        while callable(step):
            step = step(list(messages))
        return ChatResponse(messages=[Message(role="assistant", contents=self._contents(step))],
                            finish_reason="length" if isinstance(step, Cut) else None,
                            usage_details={"input_token_count": 100, "output_token_count": 20})

    def _contents(self, step: Step) -> list[Content]:
        if isinstance(step, str):
            return [Content.from_text(str(step))]
        calls = [step] if isinstance(step, tuple) else list(step)
        out = []
        for name, args in calls:
            self._calls += 1
            out.append(Content.from_function_call(call_id=f"call_{self._calls}", name=name,
                                                  arguments=json.dumps(args, ensure_ascii=False)))
        return out


def tool_results(messages: Sequence[Message], name: str | None = None) -> list[Any]:
    """Results of earlier tool calls (parsed JSON when possible), oldest first; only `name`'s when given."""
    names = {}
    for m in messages:
        for c in m.contents:
            if c.type == "function_call":
                names[c.call_id] = c.name
    out = []
    for m in messages:
        for c in m.contents:
            if c.type != "function_result" or (name and names.get(c.call_id) != name):
                continue
            raw = c.result
            if isinstance(raw, list):
                raw = "\n".join(t for x in raw if (t := getattr(x, "text", None)))
            try:
                out.append(json.loads(raw) if isinstance(raw, str) else raw)
            except ValueError:
                out.append(raw)
    return out


def place_from_ticket(**override: Any) -> Callable[[Sequence[Message]], Step]:
    """Step: call place_stock_order with the arguments preparar_orden returned (optionally altered)."""
    def step(messages: Sequence[Message]) -> Step:
        last = tool_results(messages, "preparar_orden")[-1]
        args = dict(last["siguiente_paso"]["argumentos"])
        args.update(override)
        return ("place_stock_order", args)
    return step
