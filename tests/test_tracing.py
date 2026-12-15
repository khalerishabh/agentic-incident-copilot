import pytest
from langgraph.checkpoint.memory import InMemorySaver
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import StatusCode

from copilot import tracing
from copilot.checkpointing import serializer
from copilot.config import TracingConfig
from copilot.graph import build_graph
from copilot.investigation import run_investigation
from copilot.state import Alert

from .agent.fake_stack import deps, draft, finding
from .agent.scripted import ScriptedFactory, answer, call

ALERT = Alert(name="HighErrorRate", service="gateway", summary="5xx above 5%")


def _script() -> ScriptedFactory:
    return ScriptedFactory(
        call("compare_services", "a", window="5m"),
        answer("payments is the likely origin"),
        answer(finding("payments", 0.8, "compare_services")),
        call("error_summary", "c", service="payments", since_minutes=15),
        answer("payments logs internal processing errors"),
        answer(finding("payments", 0.85, "error_summary")),
        call("recent_commits", "d", service="payments", since_hours=24),
        answer("no recent commits"),
        answer(finding(None, 0.1)),
        answer(draft("restart", "payments")),
    )


@pytest.fixture
def spans():
    exporter = InMemorySpanExporter()

    def collect(**cfg):
        tracing.setup(TracingConfig(enabled=True, **cfg), SimpleSpanProcessor(exporter))
        return exporter

    yield collect
    tracing.shutdown()


async def _investigate(incident_id: str) -> dict:
    factory = _script()
    graph = build_graph(checkpointer=InMemorySaver(serde=serializer()), deps=deps(factory))
    return await run_investigation(graph, incident_id, ALERT)


async def test_one_trace_holds_every_agent_llm_call_and_tool_call(spans):
    exporter = spans()
    state = await _investigate("inc-1")
    assert state["approval"] == "pending"

    finished = exporter.get_finished_spans()
    by_name = {s.name: s for s in finished}
    root = by_name["investigate HighErrorRate on gateway"]
    assert root.parent is None
    assert root.attributes["session.id"] == "inc-1"
    assert root.attributes["incident.approval"] == "pending"
    assert "restart" in root.attributes["output.value"]
    assert {s.context.trace_id for s in finished} == {root.context.trace_id}

    metrics = by_name["metrics_agent"]
    assert metrics.attributes["openinference.span.kind"] == "AGENT"
    assert metrics.parent.span_id == root.context.span_id
    assert by_name["runbooks"].attributes["openinference.span.kind"] == "RETRIEVER"

    tool = by_name["tool compare_services"]
    assert tool.attributes["openinference.span.kind"] == "TOOL"
    assert tool.attributes["input.value"] == '{"window":"5m"}'
    assert '"error_pct":25.0' in tool.attributes["output.value"]
    assert tool.status.status_code != StatusCode.ERROR

    llm = [s for s in finished if s.attributes["openinference.span.kind"] == "LLM"]
    assert len(llm) == 10
    first = llm[0]
    assert first.attributes["llm.token_count.total"] == 100
    assert first.attributes["llm.input_messages.0.message.role"] == "system"
    assert "Find which service" in first.attributes["llm.input_messages.1.message.content"]
    fn = "llm.output_messages.0.message.tool_calls.0.tool_call.function"
    assert first.attributes[f"{fn}.name"] == "compare_services"


async def test_waiting_for_approval_is_not_an_error(spans):
    exporter = spans()
    await _investigate("inc-2")
    approval = next(s for s in exporter.get_finished_spans() if s.name == "approval")
    assert approval.attributes["graph.interrupted"] is True
    assert approval.status.status_code != StatusCode.ERROR


async def test_content_capture_can_be_turned_off(spans):
    exporter = spans(capture_content=False)
    await _investigate("inc-3")
    for s in exporter.get_finished_spans():
        keys = set(s.attributes)
        assert "input.value" not in keys and "output.value" not in keys
        assert not any(k.startswith("llm.input_messages") for k in keys)
    llm = [s for s in exporter.get_finished_spans() if s.name.startswith("llm step")]
    assert llm and all("llm.token_count.total" in s.attributes for s in llm)


async def test_failed_tool_calls_are_marked_as_errors(spans):
    exporter = spans()
    factory = ScriptedFactory(
        call("no_such_tool", "a"),
        answer("giving up"),
        answer(finding(None, 0.1)),
        call("error_summary", "c", service="payments", since_minutes=15),
        answer("payments errors"),
        answer(finding("payments", 0.85, "error_summary")),
        call("recent_commits", "d", service="payments", since_hours=24),
        answer("no recent commits"),
        answer(finding(None, 0.1)),
        answer(draft("restart", "payments")),
    )
    graph = build_graph(checkpointer=InMemorySaver(serde=serializer()), deps=deps(factory))
    await run_investigation(graph, "inc-4", ALERT)
    bad = next(s for s in exporter.get_finished_spans() if s.name == "tool no_such_tool")
    assert bad.status.status_code == StatusCode.ERROR
    assert "unknown tool" in bad.attributes["output.value"]


def test_tracing_is_off_unless_enabled():
    assert tracing.setup(TracingConfig(enabled=False)) is False
    with tracing.span("x", "CHAIN") as s:
        assert not s.is_recording()
