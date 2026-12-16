"""OpenTelemetry tracing for investigations.

Spans follow the OpenInference conventions (openinference.span.kind, input.value,
llm.token_count.*), so Phoenix shows them as agent, LLM and tool steps with prompts and
token counts. Any other OTLP backend shows the same spans with plain attributes.

Tracing is off unless enabled in config. While off, every helper here is a cheap no-op."""

import json
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Any, Literal

from langchain_core.messages import BaseMessage
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import SpanProcessor, TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import Span, Status, StatusCode

from .config import TracingConfig

SpanKind = Literal["CHAIN", "AGENT", "LLM", "TOOL", "RETRIEVER"]
ROLES = {"human": "user", "ai": "assistant", "system": "system", "tool": "tool"}


class _State:
    def __init__(self) -> None:
        self.provider: TracerProvider | None = None
        self.tracer: trace.Tracer = trace.NoOpTracer()
        self.capture = False
        self.max_chars = 8000


_state = _State()


def setup(
    cfg: TracingConfig, processor: SpanProcessor | None = None, export: bool | None = None
) -> bool:
    """Start recording spans. By default they go to the OTLP endpoint when tracing is
    enabled. `processor` also receives every span (tests and the eval collect them in
    memory); with a processor, spans are exported only if `export` is true.
    Returns whether spans are being recorded."""
    shutdown()
    export = cfg.enabled and processor is None if export is None else export
    processors: list[SpanProcessor] = [processor] if processor is not None else []
    if export:
        from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter

        processors.append(BatchSpanProcessor(OTLPSpanExporter(endpoint=cfg.otlp_endpoint)))
    if not processors:
        return False
    provider = TracerProvider(
        resource=Resource.create(
            {"service.name": "incident-copilot", "openinference.project.name": cfg.project}
        )
    )
    for p in processors:
        provider.add_span_processor(p)
    _state.provider = provider
    _state.tracer = provider.get_tracer("copilot")
    _state.capture = cfg.capture_content
    _state.max_chars = cfg.max_attribute_chars
    return True


def shutdown() -> None:
    """Flush pending spans and stop. Short-lived scripts must call this before exiting."""
    global _state
    if _state.provider is not None:
        _state.provider.shutdown()
    _state = _State()


def _text(value: Any) -> str:
    if not isinstance(value, str):
        value = json.dumps(value, default=_jsonable, separators=(",", ":"))
    if len(value) > _state.max_chars:
        return value[: _state.max_chars] + f"...[truncated {len(value) - _state.max_chars}]"
    return value


def _jsonable(value: Any) -> Any:
    if hasattr(value, "model_dump"):
        return value.model_dump()
    return str(value)


@contextmanager
def span(name: str, kind: SpanKind, attributes: dict[str, Any] | None = None) -> Iterator[Span]:
    """A span that becomes the parent of spans started inside it, including in LangGraph
    nodes. Exceptions mark it as failed and propagate, except LangGraph's interrupt, which
    is how the graph pauses for approval and is not a failure."""
    attrs = {"openinference.span.kind": kind, **(attributes or {})}
    with _state.tracer.start_as_current_span(
        name, attributes=attrs, record_exception=False, set_status_on_exception=False
    ) as current:
        try:
            yield current
        except Exception as exc:
            if type(exc).__name__ == "GraphInterrupt":
                current.set_attribute("graph.interrupted", True)
            else:
                current.record_exception(exc)
                current.set_status(Status(StatusCode.ERROR, f"{type(exc).__name__}: {exc}"))
            raise


def set_input(current: Span, value: Any) -> None:
    if _state.capture and current.is_recording():
        current.set_attribute("input.value", _text(value))
        current.set_attribute("input.mime_type", _mime(value))


def set_output(current: Span, value: Any) -> None:
    if _state.capture and current.is_recording():
        current.set_attribute("output.value", _text(value))
        current.set_attribute("output.mime_type", _mime(value))


def _mime(value: Any) -> str:
    return "text/plain" if isinstance(value, str) else "application/json"


def fail(current: Span, message: str) -> None:
    current.set_status(Status(StatusCode.ERROR, message))


def record_tokens(current: Span, message: Any) -> None:
    usage = getattr(message, "usage_metadata", None) or {}
    for key, attr in (
        ("input_tokens", "llm.token_count.prompt"),
        ("output_tokens", "llm.token_count.completion"),
        ("total_tokens", "llm.token_count.total"),
    ):
        if key in usage:
            current.set_attribute(attr, int(usage[key]))


def record_llm_call(
    current: Span, model_name: str, messages: Sequence[BaseMessage], reply: Any
) -> None:
    """Model, token counts, and (when content capture is on) every message sent and the
    reply, including any tool calls the model made."""
    if not current.is_recording():
        return
    current.set_attribute("llm.model_name", model_name)
    record_tokens(current, reply)
    if not _state.capture:
        return
    for i, msg in enumerate(messages):
        prefix = f"llm.input_messages.{i}.message"
        current.set_attribute(f"{prefix}.role", ROLES.get(msg.type, msg.type))
        current.set_attribute(f"{prefix}.content", _text(_content(msg)))
    out = "llm.output_messages.0.message"
    current.set_attribute(f"{out}.role", "assistant")
    current.set_attribute(f"{out}.content", _text(_content(reply)))
    for j, call in enumerate(getattr(reply, "tool_calls", None) or []):
        fn = f"{out}.tool_calls.{j}.tool_call.function"
        current.set_attribute(f"{fn}.name", str(call.get("name")))
        current.set_attribute(f"{fn}.arguments", _text(call.get("args") or {}))


def _content(msg: Any) -> str:
    content = getattr(msg, "content", msg)
    return content if isinstance(content, str) else json.dumps(content, default=str)


def model_name(llm: Any) -> str:
    return str(getattr(llm, "model", None) or getattr(llm, "model_name", None) or "unknown")
