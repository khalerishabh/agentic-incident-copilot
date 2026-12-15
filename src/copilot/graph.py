import functools
import inspect
from collections.abc import Callable
from typing import Any

from langgraph.graph import END, START, StateGraph

from . import tracing
from .config import settings as default_settings
from .llm import default_factory
from .mcp_tools import load_tools
from .nodes.approval import after_approval, approval_gate
from .nodes.executor import executor
from .nodes.investigators import Deps, make_investigator
from .nodes.rca_writer import make_rca_writer
from .nodes.runbooks import make_runbook_lookup
from .nodes.supervisor import make_supervisor
from .state import IncidentState

NODE_KINDS: dict[str, tracing.SpanKind] = {
    "metrics_agent": "AGENT",
    "logs_agent": "AGENT",
    "code_agent": "AGENT",
    "runbooks": "RETRIEVER",
}


def traced(name: str, fn: Callable[..., Any]) -> Callable[..., Any]:
    """Run a node inside its own span, with what it returned as the span's output."""
    kind = NODE_KINDS.get(name, "CHAIN")

    if inspect.iscoroutinefunction(fn):

        @functools.wraps(fn)
        async def run_async(state: IncidentState) -> Any:
            with tracing.span(name, kind) as span:
                result = await fn(state)
                tracing.set_output(span, result)
                return result

        return run_async

    @functools.wraps(fn)
    def run_sync(state: IncidentState) -> Any:
        with tracing.span(name, kind) as span:
            result = fn(state)
            tracing.set_output(span, result)
            return result

    return run_sync


async def _load_tools(server: str, allow: set[str] | None) -> Any:
    return await load_tools(server, allow=allow)


def default_deps() -> Deps:
    return Deps(settings=default_settings, factory=default_factory(), load_tools=_load_tools)


def build_graph(checkpointer: Any = None, deps: Deps | None = None) -> Any:
    """supervisor -> metrics -> logs -> code -> runbooks -> rca_writer -> approval -> executor.

    Investigators run one after another and each sees what the earlier ones found."""
    deps = deps or default_deps()
    nodes: dict[str, Any] = {
        "supervisor": make_supervisor(deps),
        "metrics_agent": make_investigator(deps, "metrics"),
        "logs_agent": make_investigator(deps, "logs"),
        "code_agent": make_investigator(deps, "code"),
        "runbooks": make_runbook_lookup(deps),
        "rca_writer": make_rca_writer(deps),
        "approval": approval_gate,
        "executor": executor,
    }
    g = StateGraph(IncidentState)
    for name, node in nodes.items():
        g.add_node(name, traced(name, node))

    g.add_edge(START, "supervisor")
    g.add_edge("supervisor", "metrics_agent")
    g.add_edge("metrics_agent", "logs_agent")
    g.add_edge("logs_agent", "code_agent")
    g.add_edge("code_agent", "runbooks")
    g.add_edge("runbooks", "rca_writer")
    g.add_edge("rca_writer", "approval")
    g.add_conditional_edges("approval", after_approval, ["executor", END])
    g.add_edge("executor", END)
    return g.compile(checkpointer=checkpointer)
