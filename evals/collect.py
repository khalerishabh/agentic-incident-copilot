from collections import defaultdict
from dataclasses import dataclass, field

from opentelemetry.context import Context
from opentelemetry.sdk.trace import ReadableSpan, Span, SpanProcessor


@dataclass
class ToolCall:
    agent: str
    tool: str
    ok: bool
    input: str
    output: str


@dataclass
class AgentSteps:
    tools: list[ToolCall] = field(default_factory=list)
    llm_seconds: list[float] = field(default_factory=list)


class SpanCollector(SpanProcessor):
    """Keeps the spans of one investigation in memory, so the eval can check findings
    against exactly what each agent's tools returned. The same spans the tracing backend
    shows: nothing extra is recorded for the eval."""

    def __init__(self) -> None:
        self.spans: list[ReadableSpan] = []

    def on_start(self, span: Span, parent_context: Context | None = None) -> None:
        return None

    def on_end(self, span: ReadableSpan) -> None:
        self.spans.append(span)

    def shutdown(self) -> None:
        return None

    def force_flush(self, timeout_millis: int = 30000) -> bool:
        return True

    def clear(self) -> None:
        self.spans.clear()

    def by_agent(self) -> dict[str, AgentSteps]:
        """Tool calls and LLM step durations grouped by the agent span they ran under
        (metrics_agent, logs_agent, code_agent, rca_writer)."""
        index = {s.context.span_id: s for s in self.spans if s.context}
        steps: dict[str, AgentSteps] = defaultdict(AgentSteps)
        for s in self.spans:
            attrs = s.attributes or {}
            kind = attrs.get("openinference.span.kind")
            if kind not in ("TOOL", "LLM"):
                continue
            owner = _owner(s, index)
            if owner is None:
                continue
            if kind == "TOOL":
                steps[owner].tools.append(
                    ToolCall(
                        agent=owner,
                        tool=str(attrs.get("tool.name", "")),
                        ok=s.status.is_ok if s.status else True,
                        input=str(attrs.get("input.value", "")),
                        output=str(attrs.get("output.value", "")),
                    )
                )
            elif s.start_time and s.end_time:
                steps[owner].llm_seconds.append((s.end_time - s.start_time) / 1e9)
        return dict(steps)


def _owner(span: ReadableSpan, index: dict[int, ReadableSpan]) -> str | None:
    """The nearest ancestor that is a graph node (an agent or the RCA writer)."""
    parent = span.parent
    while parent is not None:
        node = index.get(parent.span_id)
        if node is None:
            return None
        kind = (node.attributes or {}).get("openinference.span.kind")
        if kind == "AGENT" or node.name == "rca_writer":
            return node.name
        parent = node.parent
    return None
