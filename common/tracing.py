"""Tracing to LangSmith over OpenTelemetry: one thread per conversation, one trace per turn, every step under it.

  turn (chain)                       user and assistant messages, kind, warnings; ERROR + exception on failure
  ├─ invoke_agent / chat (MAF)       each model call: model, tokens, messages (when sensitive data is on)
  ├─ tool:<name> (tool)              arguments and output; ERROR when it raised or returned a ToolError
  │   ├─ execute_tool (MAF)
  │   ├─ retrieval (retriever)       query, filters, hits, confidence, abstention, degraded stages
  │   ├─ policy.evaluate (chain)     verdict, failed rules, maximum amount
  │   └─ gateway:<tool> (tool)       every Alpaca call the code makes on its own
  ├─ order.decision (chain)          approval, expiry, revalidation
  └─ validate (chain)                removed citations, unsupported figures

Threads: the turn is always the root of its trace, even inside an HTTP request, and carries `thread_id` = session id
(random per conversation). `ThreadProcessor` copies it to every step, so filters and token counts work per thread.
Tokens are counted once: only MAF's `chat` spans are LLM runs.

Exporter: OTLP over HTTP to `{LANGSMITH_ENDPOINT}/otel/v1/traces` with headers `x-api-key` and `Langsmith-Project`
(the contract of the langsmith SDK 0.18 OTel client). Span attributes LangSmith reads: `langsmith.span.kind`,
`langsmith.trace.name`, `langsmith.metadata.<key>`, `langsmith.span.tags`, and `gen_ai.prompt` / `gen_ai.completion`
(JSON) for inputs and outputs.

Contents (inputs, outputs, messages) are attached only with ENABLE_SENSITIVE_DATA=true; secrets are redacted either
way. Errors (type, message, code) are always attached: they are what a failed turn needs to be debugged.
Without a provider configured every call here is a cheap no-op, so the code is traced the same in tests and prod.
"""
from __future__ import annotations

import json
import logging
import os
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.sdk.trace import ReadableSpan, SpanProcessor, TracerProvider
from opentelemetry.trace import Span, Status, StatusCode

log = logging.getLogger(__name__)
TRACER_NAME = "asesoria"
MAX_ATTR_CHARS = 32_000
SPAN_KIND = "langsmith.span.kind"
THREAD_ID = "langsmith.metadata.thread_id"
_content = False


def content_enabled() -> bool:
    return _content


def set_content(enabled: bool) -> None:
    """Attach inputs and outputs to spans (ENABLE_SENSITIVE_DATA). Also turns on MAF's sensitive telemetry."""
    global _content
    _content = enabled
    from agent_framework.observability import OBSERVABILITY_SETTINGS
    OBSERVABILITY_SETTINGS.enable_sensitive_data = enabled


class ThreadProcessor(SpanProcessor):
    """Every step inherits its turn's thread id. MAF's agent span repeats the tokens of its model calls, so it is
    marked as a chain, which LangSmith does not add up."""

    def on_start(self, span: Span, parent_context: Context | None = None) -> None:
        parent = trace.get_current_span(parent_context)
        thread = (parent.attributes or {}).get(THREAD_ID) if isinstance(parent, ReadableSpan) else None
        if thread:
            span.set_attribute(THREAD_ID, thread)
        if isinstance(span, ReadableSpan) and span.name.startswith("invoke_agent"):
            span.set_attribute(SPAN_KIND, "chain")


def setup_langsmith(settings=None, *, extra_exporters: list | None = None) -> str | None:
    """Send traces to LangSmith when LANGSMITH_API_KEY is set. Returns the project name, or None if off.
    Call once at startup, before the first turn."""
    from common.settings import get_settings
    s = settings or get_settings()
    if not s.langsmith_api_key or not s.langsmith_tracing:
        return None
    from agent_framework.observability import configure_otel_providers
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

    os.environ.setdefault("ANTHROPIC_OPEN_TELEMETRY", "false")     # the SDK's span repeats MAF's `chat` span
    exporter = OTLPSpanExporter(endpoint=f"{s.langsmith_endpoint.rstrip('/')}/otel/v1/traces",
                                headers={"x-api-key": s.require("langsmith_api_key"),
                                         "Langsmith-Project": s.langsmith_project})
    configure_otel_providers(service_name=TRACER_NAME, exporters=[exporter, *(extra_exporters or [])],
                             enable_sensitive_data=s.enable_sensitive_data)
    provider = trace.get_tracer_provider()
    if isinstance(provider, TracerProvider):
        provider.add_span_processor(ThreadProcessor())
    set_content(s.enable_sensitive_data)
    log.info("tracing to LangSmith project %s", s.langsmith_project)
    return s.langsmith_project


def flush(timeout_ms: int = 5000) -> None:
    """Export pending spans now (the CLI exits right after the last turn)."""
    provider = trace.get_tracer_provider()
    if hasattr(provider, "force_flush"):
        provider.force_flush(timeout_ms)


def _json(value: Any) -> str:
    from common.redaction import redact
    try:
        text = json.dumps(redact(value), ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        text = str(value)
    return text if len(text) <= MAX_ATTR_CHARS else text[:MAX_ATTR_CHARS] + "…[truncado]"


class Traced:
    """A span plus helpers that respect the content switch."""

    def __init__(self, span: Span):
        self.span = span

    def set(self, **attrs: Any) -> None:
        for k, v in attrs.items():
            if v is not None:
                self.span.set_attribute(f"langsmith.metadata.{k}", v if isinstance(v, str | int | float | bool)
                                        else _json(v))

    def inputs(self, value: Any) -> None:
        if _content:
            self.span.set_attribute("gen_ai.prompt", _json(value))

    def outputs(self, value: Any) -> None:
        if _content:
            self.span.set_attribute("gen_ai.completion", _json(value))

    def usage(self, input_tokens: int, output_tokens: int) -> None:
        self.span.set_attribute("gen_ai.usage.input_tokens", input_tokens)
        self.span.set_attribute("gen_ai.usage.output_tokens", output_tokens)
        self.span.set_attribute("gen_ai.usage.total_tokens", input_tokens + output_tokens)

    def fail(self, message: str, exc: BaseException | None = None, code: str | None = None) -> None:
        """Mark the step failed. Errors are always attached, contents or not."""
        if exc is not None:
            self.span.record_exception(exc)
        self.span.set_status(Status(StatusCode.ERROR, message[:500]))
        self.span.set_attribute("langsmith.metadata.error", message[:2000])
        if code:
            self.span.set_attribute("langsmith.metadata.error_code", code)


@contextmanager
def span(name: str, kind: str = "chain", *, inputs: Any = None, tags: list[str] | None = None,
         root: bool = False, **metadata: Any) -> Iterator[Traced]:
    """A LangSmith run. kind: chain | tool | retriever | llm. An exception escaping the block is recorded. `root`
    starts a trace of its own, whatever span is active."""
    tracer = trace.get_tracer(TRACER_NAME)
    with tracer.start_as_current_span(name, context=Context() if root else None, record_exception=False,
                                      set_status_on_exception=False) as s:
        t = Traced(s)
        s.set_attribute(SPAN_KIND, kind)
        s.set_attribute("langsmith.trace.name", name)
        if tags:
            s.set_attribute("langsmith.span.tags", ",".join(tags))
        t.set(**metadata)
        if inputs is not None:
            t.inputs(inputs)
        try:
            yield t
        except BaseException as e:
            t.fail(f"{type(e).__name__}: {e}", e)
            raise


def message(role: str, content: str, **extra: Any) -> dict:
    """Input or output of a turn in the shape LangSmith shows as a conversation."""
    return {"messages": [{"role": role, "content": content}], **extra}


def current() -> Traced:
    """The active span (a no-op one outside any trace), to add metadata or mark it failed."""
    return Traced(trace.get_current_span())


def current_trace_id() -> str | None:
    ctx = trace.get_current_span().get_span_context()
    return format(ctx.trace_id, "032x") if ctx.is_valid else None
