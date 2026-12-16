import asyncio

import pytest
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from langchain_core.tools import StructuredTool, ToolException

from copilot.agent.loop import run_agent, tool_output_text
from copilot.config import AgentLimits

from .scripted import ScriptedChatModel, answer, call, usage

LIMITS = AgentLimits(
    max_steps=6, max_tool_failures=2, tool_timeout_seconds=0.2, max_tool_output_chars=600
)


def _tools(counter: dict[str, int] | None = None):
    counter = counter if counter is not None else {}

    async def service_red(service: str, window: str = "5m") -> str:
        counter["service_red"] = counter.get("service_red", 0) + 1
        return f'{{"service": "{service}", "error_ratio": 0.4}}'

    async def broken(service: str) -> str:
        raise ToolException("metrics/prometheus: unavailable after 3 attempts (timed out)")

    async def slow(service: str) -> str:
        await asyncio.sleep(5)
        return "never"

    async def huge() -> str:
        return "x" * 5000

    return [
        StructuredTool.from_function(coroutine=fn, name=fn.__name__, description=fn.__name__)
        for fn in (service_red, broken, slow, huge)
    ]


async def _run(*script, tools=None, budget=60_000, limits=LIMITS):
    model = ScriptedChatModel(script=list(script))
    run = await run_agent(
        model, tools if tools is not None else _tools(), "sys", "task", limits, budget
    )
    return run, model


async def test_tool_result_reaches_the_model_and_tokens_add_up():
    run, model = await _run(
        call("service_red", service="payments", tokens=120),
        answer("payments is failing", tokens=60),
    )
    assert run.stopped == "answered"
    assert run.final_text == "payments is failing"
    assert run.tokens == 180
    assert run.steps == 2
    tool_msg = model.seen[1][-1]
    assert isinstance(tool_msg, ToolMessage) and '"error_ratio": 0.4' in tool_msg.content
    assert model.bound_tool_names == ["service_red", "broken", "slow", "huge"]


async def test_unknown_tool_is_explained_and_the_run_continues():
    run, model = await _run(call("get_everything"), answer("done"))
    assert run.stopped == "answered"
    feedback = model.seen[1][-1].content
    assert "unknown tool 'get_everything'" in feedback
    assert "service_red" in feedback
    assert run.tool_failures == 1


async def test_tool_errors_are_fed_back_and_repeated_failures_stop_the_run():
    run, model = await _run(
        call("broken", "a", service="x"), call("broken", "b", service="y"), answer("unreachable")
    )
    assert run.stopped == "too_many_failures"
    assert "unavailable after 3 attempts" in model.seen[1][-1].content
    assert model.seen[1][-1].status == "error"


async def test_slow_tools_time_out():
    run, _ = await _run(call("slow", service="x"), answer("ok"))
    assert run.tool_calls[0].error.startswith("tool timed out")
    assert run.stopped == "answered"


async def test_identical_repeat_calls_are_answered_from_the_first_result():
    counter: dict[str, int] = {}
    run, model = await _run(
        call("service_red", "a", service="payments"),
        call("service_red", "b", service="payments"),
        answer("done"),
        tools=_tools(counter),
    )
    assert counter["service_red"] == 1
    assert run.tool_calls[1].repeated is True
    assert "You already called this tool" in model.seen[2][-1].content


async def test_malformed_tool_call_gets_a_correction_prompt():
    bad = AIMessage(
        content="",
        invalid_tool_calls=[
            {
                "name": "service_red",
                "args": "{service: payments",
                "id": "x",
                "error": "invalid JSON",
                "type": "invalid_tool_call",
            }
        ],
        usage_metadata=usage(40),
    )
    run, model = await _run(bad, call("service_red", service="payments"), answer("ok"))
    assert run.stopped == "answered"
    assert isinstance(model.seen[1][-1], HumanMessage)
    assert "could not be parsed" in model.seen[1][-1].content


async def test_a_model_that_never_stops_calling_tools_hits_max_steps():
    script = [call("service_red", f"c{i}", service=f"s{i}") for i in range(3)]
    run, _ = await _run(*script, limits=AgentLimits(max_steps=3))
    assert run.stopped == "max_steps"
    assert run.steps == 3


async def test_token_budget_stops_before_the_next_llm_call():
    run, _ = await _run(call("service_red", tokens=900, service="a"), answer("x"), budget=800)
    assert run.stopped == "budget"
    assert run.steps == 1


async def test_llm_failure_is_reported_not_raised():
    run, _ = await _run(ConnectionError("ollama is not running"))
    assert run.stopped == "llm_error"
    assert "ollama is not running" in run.error


async def test_large_tool_output_is_truncated():
    run, model = await _run(call("huge"), answer("ok"))
    content = model.seen[1][-1].content
    assert len(content) < 700
    assert "truncated 4400 characters" in content


async def test_extra_calls_in_one_step_are_skipped_with_an_explanation():
    many = AIMessage(
        content="",
        tool_calls=[
            {
                "name": "service_red",
                "args": {"service": f"s{i}"},
                "id": f"c{i}",
                "type": "tool_call",
            }
            for i in range(5)
        ],
        usage_metadata=usage(80),
    )
    run, model = await _run(many, answer("ok"), limits=AgentLimits(max_tool_calls_per_step=2))
    sent = [m for m in model.seen[1] if isinstance(m, ToolMessage)]
    assert len(sent) == 5
    assert sum("Skipped" in m.content for m in sent) == 3
    assert len(run.tool_calls) == 2


@pytest.mark.parametrize(
    "raw, text",
    [
        ("plain", "plain"),
        ([{"type": "text", "text": "a"}, {"type": "text", "text": "b"}], "a\nb"),
        (({"k": 1}, None), '{"k": 1}'),
    ],
)
def test_tool_output_text_flattens_mcp_content(raw, text):
    assert tool_output_text(raw) == text


class _GpuHiccup(Exception):
    status_code = 500


async def test_a_transient_server_error_is_retried_once(monkeypatch):
    from copilot import llm

    monkeypatch.setattr(llm, "RETRY_DELAY_SECONDS", 0)
    run, _ = await _run(_GpuHiccup("CUDA error: the function failed to launch"), answer("ok"))
    assert run.stopped == "answered" and run.final_text == "ok"


async def test_repeated_server_errors_still_end_the_run(monkeypatch):
    from copilot import llm

    monkeypatch.setattr(llm, "RETRY_DELAY_SECONDS", 0)
    run, _ = await _run(_GpuHiccup("down"), _GpuHiccup("still down"), answer("never"))
    assert run.stopped == "llm_error" and "still down" in run.error
