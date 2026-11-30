"""Run one agent against one MCP server with the configured local model, and show every step.

    python scripts/agent_smoke.py metrics "HighErrorRate on gateway. Where do errors start?"
    python scripts/agent_smoke.py logs "What errors is payments logging?"

Needs Ollama running with the model in copilot.yaml pulled, and the MCP server up
(docker compose up -d --wait).
"""

import json
import sys
import time

from pydantic import BaseModel, Field

from copilot.agent.loop import run_agent
from copilot.agent.structured import StructuredOutputError, structured_output
from copilot.config import settings
from copilot.llm import default_factory
from copilot.mcp_tools import load_tools, server_urls
from mcp_servers.common.runtime import run

SYSTEM = """You are an on-call investigator with read-only tools for one system.
Use the tools to gather evidence about the problem you are given. Prefer summary tools
before detailed ones. Never invent tool names or arguments. When you have enough evidence,
stop calling tools and answer in a few sentences: what you found, and which service the
evidence points to."""


class Finding(BaseModel):
    summary: str = Field(description="What the evidence shows, in two or three sentences")
    suspected_service: str | None = Field(description="Service where the problem originates")
    confidence: float = Field(ge=0, le=1)


async def main() -> int:
    if len(sys.argv) < 3 or sys.argv[1] not in server_urls():
        print(__doc__)
        return 2
    server, task = sys.argv[1], " ".join(sys.argv[2:])
    try:
        tools = await load_tools(server)
    except Exception as exc:
        print(f"Could not load tools from the {server} MCP server: {exc}")
        return 1

    factory = default_factory()
    names = [t.name for t in tools]
    print(f"model {settings.llm.model}, num_ctx {settings.llm.num_ctx}, tools {names}\n")
    started = time.perf_counter()
    result = await run_agent(
        factory.chat(think=settings.llm.think_for_tools),
        tools,
        SYSTEM,
        task,
        settings.agents,
        settings.budget.tokens_per_incident,
    )
    loop_seconds = time.perf_counter() - started

    for i, call in enumerate(result.tool_calls, 1):
        status = "repeat" if call.repeated else ("ok" if call.ok else f"FAILED: {call.error}")
        print(f"{i}. {call.name}({json.dumps(call.args)}) {call.duration_ms:.0f}ms {status}")
    print(
        f"\nstopped: {result.stopped} after {result.steps} steps, {result.tokens} tokens, "
        f"{loop_seconds:.1f}s"
    )
    if result.stopped == "llm_error":
        print(f"LLM error: {result.error}")
        print("Is Ollama running, and is the model pulled? Try: ollama ps / ollama list")
        return 1
    print(f"\nanswer:\n{result.final_text or '(no answer)'}\n")

    started = time.perf_counter()
    try:
        finding = await structured_output(
            factory,
            Finding,
            result.messages,
            "Summarise your investigation as a finding.",
            retries=settings.agents.structured_output_retries,
        )
    except StructuredOutputError as exc:
        print(f"structured output failed: {exc}")
        return 1
    print(
        f"structured finding ({finding.attempts} attempt(s), {finding.tokens} tokens, "
        f"{time.perf_counter() - started:.1f}s):"
    )
    print(finding.value.model_dump_json(indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(run(main()))
