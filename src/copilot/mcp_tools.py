import json
from typing import Any

from fastmcp import Client
from langchain_core.tools import BaseTool, StructuredTool, ToolException

from .config import MCPConfig, settings


def server_urls(cfg: MCPConfig | None = None) -> dict[str, str]:
    cfg = cfg or settings.mcp
    return {
        "logs": cfg.logs_url,
        "metrics": cfg.metrics_url,
        "github": cfg.github_url,
        "runbook": cfg.runbook_url,
    }


def _result_text(result: Any) -> str:
    """Prefer the structured result, as compact JSON; fall back to the text blocks."""
    data = getattr(result, "structured_content", None)
    if isinstance(data, dict):
        payload = data.get("result", data) if set(data) == {"result"} else data
        return json.dumps(payload, default=str, separators=(",", ":"))
    texts = [getattr(block, "text", "") for block in getattr(result, "content", []) or []]
    return "\n".join(t for t in texts if t)


def _input_schema(spec: Any) -> dict[str, Any]:
    """FastMCP 4 (MCP SDK 2) renamed inputSchema to input_schema; support both."""
    schema = getattr(spec, "input_schema", None)
    if schema is None:
        schema = getattr(spec, "inputSchema", None)
    return dict(schema or {"type": "object", "properties": {}})


def _make_caller(target: Any, tool_name: str) -> Any:
    async def call(**kwargs: Any) -> str:
        async with Client(target) as client:
            result = await client.call_tool(tool_name, kwargs, raise_on_error=False)
        text = _result_text(result)
        if result.is_error:
            raise ToolException(text or f"{tool_name} failed")
        return text

    return call


async def load_tools(
    server: str, target: Any = None, allow: set[str] | None = None
) -> list[BaseTool]:
    """Expose one MCP server's tools as LangChain tools. Each agent gets only its own
    server's tools, optionally narrowed further with `allow`: small models choose better
    from a short list. `target` is a URL, or a FastMCP server object in tests."""
    target = target if target is not None else server_urls()[server]
    async with Client(target) as client:
        specs = await client.list_tools()
    tools: list[BaseTool] = []
    for spec in specs:
        if allow is not None and spec.name not in allow:
            continue
        tools.append(
            StructuredTool(
                name=spec.name,
                description=(spec.description or spec.name).strip(),
                args_schema=_input_schema(spec),
                coroutine=_make_caller(target, spec.name),
                metadata={"mcp_server": server},
            )
        )
    return tools
