import json
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from langchain_core.tools import BaseTool

from ..agent import prompts
from ..agent.findings import finding_model
from ..agent.loop import run_agent
from ..agent.structured import structured_output
from ..alerts import window_minutes
from ..config import Settings
from ..llm import LLMFactory
from ..state import AgentName, AgentReport, Alert, EvidenceItem, IncidentState

ToolLoader = Callable[[str, set[str] | None], Awaitable[list[BaseTool]]]
RCA_RESERVE_TOKENS = 6000
MIN_AGENT_TOKENS = 3000


@dataclass
class Deps:
    """Everything the graph's nodes need from outside, so tests can swap each piece."""

    settings: Settings
    factory: LLMFactory
    load_tools: ToolLoader


@dataclass(frozen=True)
class InvestigatorSpec:
    name: AgentName
    server: str
    system: str
    tools: frozenset[str] | None = None


SPECS: dict[AgentName, InvestigatorSpec] = {
    "metrics": InvestigatorSpec(
        "metrics",
        "metrics",
        prompts.METRICS,
        frozenset(
            {
                "compare_services",
                "upstream_errors",
                "upstream_latency",
                "red_timeline",
                "service_red",
                "resource_usage",
            }
        ),
    ),
    "logs": InvestigatorSpec(
        "logs", "logs", prompts.LOGS, frozenset({"error_summary", "search_logs", "trace_request"})
    ),
    "code": InvestigatorSpec(
        "code", "github", prompts.CODE, frozenset({"recent_commits", "commit_diff"})
    ),
}


def leading_suspect(reports: list[AgentReport]) -> AgentReport | None:
    with_evidence = [
        r for r in reports if r.status == "ok" and r.evidence_found and r.suspected_service
    ]
    return max(with_evidence, key=lambda r: r.confidence, default=None)


def _earlier(reports: list[AgentReport]) -> str:
    lines = []
    for r in reports:
        if r.status != "ok":
            lines.append(f"- {r.agent}: no result ({r.status}: {r.error or r.stopped})")
        elif not r.evidence_found:
            lines.append(f"- {r.agent}: found nothing abnormal. {r.summary}")
        else:
            lines.append(
                f"- {r.agent}: points at {r.suspected_service} "
                f"(confidence {r.confidence:.2f}). {r.summary}"
            )
    return "\n".join(lines)


def build_task(
    name: AgentName, alert: Alert, reports: list[AgentReport], lookback: int = 15
) -> str:
    """Each investigator gets the alert plus what earlier ones concluded, so it can confirm
    or refute a lead instead of starting from scratch."""
    alert_line = f"Alert {alert.name} fired on {alert.service}."
    if alert.summary:
        alert_line += f" {alert.summary}"
    if alert.starts_at:
        alert_line += f" It started at {alert.starts_at}."
    suspect = leading_suspect(reports)
    if name == "metrics":
        return (
            f"{alert_line}\nFind which service the problem starts in, and when it started. "
            f"Use window '5m' for rates and minutes={lookback} for red_timeline."
        )
    context = f"\n\nEarlier findings:\n{_earlier(reports)}" if reports else ""
    target = suspect.suspected_service if suspect else alert.service
    if name == "logs":
        lead = (
            f"Metrics point at {target}. Confirm or refute this from the logs, following "
            "downstream_failures if they lead elsewhere."
            if suspect
            else f"Start from {target} and follow downstream_failures if there are any."
        )
        window = f" Look at the last {lookback} minutes (since_minutes={lookback})."
        return f"{alert_line}\n{lead}{window}{context}"
    return (
        f"{alert_line}\nCheck whether a recent code change to {target} explains the "
        f"problem.{context}"
    )


def agent_budget(settings: Settings, used: int, agents_left: int) -> int:
    free = settings.budget.tokens_per_incident - used - RCA_RESERVE_TOKENS
    return max(MIN_AGENT_TOKENS, free // max(agents_left, 1))


async def investigate(
    deps: Deps, spec: InvestigatorSpec, alert: Alert, reports: list[AgentReport], budget: int
) -> AgentReport:
    """Run one investigator end to end. Any failure becomes a report saying so, so the
    incident continues with partial evidence instead of stopping."""
    started = time.perf_counter()
    settings = deps.settings
    try:
        tools = await deps.load_tools(spec.server, set(spec.tools) if spec.tools else None)
    except Exception as exc:
        return AgentReport(
            agent=spec.name,
            status="failed",
            error=f"could not load {spec.server} tools: {exc}",
            seconds=round(time.perf_counter() - started, 1),
        )
    tool_names = {t.name for t in tools}
    run = await run_agent(
        deps.factory.chat(think=settings.llm.think_for_tools),
        tools,
        spec.system,
        build_task(
            spec.name, alert, reports, window_minutes(alert, settings.agents.lookback_minutes)
        ),
        settings.agents,
        budget,
    )
    report = AgentReport(
        agent=spec.name,
        status="ok",
        stopped=run.stopped,
        steps=run.steps,
        tool_calls=len(run.tool_calls),
        tool_failures=run.tool_failures,
        tokens=run.tokens,
    )
    if run.stopped == "llm_error":
        report.status, report.error = "failed", run.error
    elif not run.tool_calls:
        report.status, report.error = "failed", "the model answered without calling any tool"
    else:
        called = sorted({c.name for c in run.tool_calls if c.ok and c.name in tool_names})
        schema = finding_model(sorted(settings.service_names), called or None)
        try:
            finding = await structured_output(
                deps.factory,
                schema,
                run.messages,
                "Summarise your investigation as a finding.",
                retries=settings.agents.structured_output_retries,
                think=settings.llm.think_for_analysis,
            )
            data: dict[str, Any] = finding.value.model_dump()
            report.tokens += finding.tokens
            report.evidence_found = data["evidence_found"]
            report.summary = data["summary"]
            report.suspected_service = data["suspected_service"]
            report.evidence = [EvidenceItem.model_validate(e) for e in data["evidence"]]
            report.confidence = data["confidence"]
        except Exception as exc:
            report.status, report.error = "failed", f"no valid finding: {exc}"
            report.summary = run.final_text[:500]
    report.seconds = round(time.perf_counter() - started, 1)
    return report


def make_investigator(deps: Deps, name: AgentName) -> Callable[[IncidentState], Awaitable[dict]]:
    spec = SPECS[name]

    async def node(state: IncidentState) -> dict:
        plan = state.get("plan", [])
        if name not in plan:
            return {}
        reports = list(state.get("reports", []))
        left = len(plan) - plan.index(name)
        budget = agent_budget(deps.settings, int(state.get("tokens_used", 0)), left)
        report = await investigate(deps, spec, state["alert"], reports, budget)
        return {"reports": [report], "tokens_used": report.tokens}

    node.__name__ = f"{name}_agent"
    return node


def reports_json(reports: list[AgentReport]) -> str:
    keep = {
        "agent",
        "status",
        "evidence_found",
        "summary",
        "suspected_service",
        "evidence",
        "confidence",
        "error",
    }
    return json.dumps([r.model_dump(include=keep) for r in reports], indent=1)
