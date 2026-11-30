import pytest
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from langchain_core.tools import ToolException

from copilot.agent.loop import run_agent
from copilot.config import AgentLimits
from copilot.mcp_tools import load_tools

from .scripted import ScriptedChatModel, answer, call


def _server() -> FastMCP:
    mcp = FastMCP("test")

    @mcp.tool
    async def service_red(service: str, window: str = "5m") -> dict:
        """Rate and errors for one service."""
        return {"service": service, "error_ratio": 0.4, "window": window}

    @mcp.tool
    async def list_services() -> list[str]:
        """Services with metrics."""
        return ["orders", "payments"]

    @mcp.tool
    async def broken(service: str) -> str:
        """Always fails."""
        raise ToolError("metrics/prometheus: unavailable after 3 attempts (timed out)")

    return mcp


async def test_tools_keep_names_descriptions_and_argument_schemas():
    tools = {t.name: t for t in await load_tools("metrics", _server())}
    assert set(tools) == {"service_red", "list_services", "broken"}
    red = tools["service_red"]
    assert red.description == "Rate and errors for one service."
    assert set(red.args) == {"service", "window"}
    assert red.metadata == {"mcp_server": "metrics"}


async def test_allow_list_narrows_what_an_agent_sees():
    tools = await load_tools("metrics", _server(), allow={"service_red"})
    assert [t.name for t in tools] == ["service_red"]


async def test_results_come_back_as_compact_json():
    tools = {t.name: t for t in await load_tools("metrics", _server())}
    assert await tools["service_red"].ainvoke({"service": "payments"}) == (
        '{"service":"payments","error_ratio":0.4,"window":"5m"}'
    )
    assert await tools["list_services"].ainvoke({}) == '["orders","payments"]'


async def test_tool_errors_raise_tool_exception_with_the_server_message():
    tools = {t.name: t for t in await load_tools("metrics", _server())}
    with pytest.raises(ToolException, match="unavailable after 3 attempts"):
        await tools["broken"].ainvoke({"service": "payments"})


async def test_agent_loop_runs_real_mcp_tools_end_to_end():
    tools = await load_tools("metrics", _server())
    model = ScriptedChatModel(
        script=[
            call("service_red", "a", service="payments"),
            call("broken", "b", service="payments"),
            answer("payments is the origin"),
        ]
    )
    run = await run_agent(model, tools, "sys", "task", AgentLimits(), 60_000)
    assert run.stopped == "answered"
    assert [c.ok for c in run.tool_calls] == [True, False]
    assert "unavailable after 3 attempts" in run.messages[-2].content
