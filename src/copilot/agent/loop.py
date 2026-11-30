import asyncio
import json
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import (
    AIMessage,
    BaseMessage,
    HumanMessage,
    SystemMessage,
    ToolMessage,
)
from langchain_core.tools import BaseTool

from ..config import AgentLimits

StopReason = Literal["answered", "max_steps", "budget", "too_many_failures", "llm_error"]


@dataclass
class ToolCallRecord:
    name: str
    args: dict[str, Any]
    ok: bool
    duration_ms: float
    error: str | None = None
    repeated: bool = False


@dataclass
class AgentRun:
    """Everything one agent did: the transcript, every tool call, tokens, and why it stopped."""

    messages: list[BaseMessage]
    tool_calls: list[ToolCallRecord] = field(default_factory=list)
    steps: int = 0
    tokens: int = 0
    stopped: StopReason = "answered"
    final_text: str = ""
    error: str | None = None

    @property
    def tool_failures(self) -> int:
        return sum(1 for c in self.tool_calls if not c.ok)


def tokens_used(message: BaseMessage) -> int:
    usage = getattr(message, "usage_metadata", None) or {}
    return int(usage.get("total_tokens", 0))


def tool_output_text(result: Any) -> str:
    """MCP tools return strings, content-block lists or objects; agents need plain text."""
    if isinstance(result, str):
        return result
    if isinstance(result, tuple) and result:
        return tool_output_text(result[0])
    if isinstance(result, list):
        parts = []
        for block in result:
            if isinstance(block, dict) and "text" in block:
                parts.append(str(block["text"]))
            elif hasattr(block, "text"):
                parts.append(str(block.text))
            else:
                parts.append(json.dumps(block, default=str))
        return "\n".join(parts)
    return json.dumps(result, default=str)


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[:limit] + f"\n...[truncated {len(text) - limit} characters]"


def _call_key(name: str, args: dict[str, Any]) -> str:
    return name + json.dumps(args, sort_keys=True, default=str)


async def run_agent(
    llm: BaseChatModel,
    tools: Sequence[BaseTool],
    system_prompt: str,
    task: str,
    limits: AgentLimits,
    token_budget: int,
) -> AgentRun:
    """Let the model call tools until it answers without one, or a limit is hit.

    Every failure becomes something the model can read and react to (an unknown tool, bad
    arguments, a tool error, a timeout) rather than an exception that ends the run. Repeated
    identical calls are answered from the earlier result, because small models often loop.
    """
    by_name = {t.name: t for t in tools}
    model = llm.bind_tools(list(tools)) if tools else llm
    run = AgentRun(messages=[SystemMessage(system_prompt), HumanMessage(task)])
    seen: dict[str, str] = {}

    for _ in range(limits.max_steps):
        if run.tokens >= token_budget:
            run.stopped = "budget"
            return run
        run.steps += 1
        try:
            ai = await model.ainvoke(run.messages)
        except Exception as exc:
            run.stopped = "llm_error"
            run.error = f"{type(exc).__name__}: {exc}"
            return run
        if not isinstance(ai, AIMessage):
            ai = AIMessage(content=str(getattr(ai, "content", ai)))
        run.tokens += tokens_used(ai)
        run.messages.append(ai)

        if not ai.tool_calls:
            if ai.invalid_tool_calls:
                bad = ai.invalid_tool_calls[0]
                run.tool_calls.append(
                    ToolCallRecord(str(bad.get("name")), {}, False, 0.0, "malformed tool call")
                )
                run.messages.append(
                    HumanMessage(
                        f"Your tool call could not be parsed ({bad.get('error') or 'invalid JSON'}"
                        "). Call the tool again with valid JSON arguments, or answer directly."
                    )
                )
                if run.tool_failures >= limits.max_tool_failures:
                    run.stopped = "too_many_failures"
                    return run
                continue
            run.final_text = str(ai.content).strip()
            run.stopped = "answered"
            return run

        for call in ai.tool_calls[: limits.max_tool_calls_per_step]:
            name, args = call["name"], call.get("args") or {}
            call_id = call.get("id") or name
            key = _call_key(name, args)
            started = time.perf_counter()
            if key in seen:
                content = (
                    "You already called this tool with these arguments. The result was:\n"
                    + seen[key]
                    + "\nUse it, or try a different tool or arguments."
                )
                run.tool_calls.append(ToolCallRecord(name, args, True, 0.0, repeated=True))
                run.messages.append(ToolMessage(content, tool_call_id=call_id, name=name))
                continue
            tool = by_name.get(name)
            if tool is None:
                error = f"unknown tool {name!r}; available tools: {sorted(by_name)}"
                result_text, ok = f"ERROR: {error}", False
            else:
                try:
                    result = await asyncio.wait_for(
                        tool.ainvoke(args), timeout=limits.tool_timeout_seconds
                    )
                    result_text, ok, error = tool_output_text(result), True, None
                except TimeoutError:
                    error = f"tool timed out after {limits.tool_timeout_seconds:.0f}s"
                    result_text, ok = f"ERROR: {error}", False
                except Exception as exc:
                    error = str(exc) or type(exc).__name__
                    result_text, ok = f"ERROR: {error}", False
            result_text = _truncate(result_text, limits.max_tool_output_chars)
            if ok:
                seen[key] = result_text
            elapsed = (time.perf_counter() - started) * 1000
            run.tool_calls.append(ToolCallRecord(name, args, ok, elapsed, error))
            run.messages.append(
                ToolMessage(
                    result_text,
                    tool_call_id=call_id,
                    name=name,
                    status="success" if ok else "error",
                )
            )

        skipped = ai.tool_calls[limits.max_tool_calls_per_step :]
        for call in skipped:
            run.messages.append(
                ToolMessage(
                    "Skipped: too many tool calls in one step. Call it again if still needed.",
                    tool_call_id=call.get("id") or call["name"],
                    name=call["name"],
                    status="error",
                )
            )
        if run.tool_failures >= limits.max_tool_failures:
            run.stopped = "too_many_failures"
            return run

    run.stopped = "max_steps"
    return run
