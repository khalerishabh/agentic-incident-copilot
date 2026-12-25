"""In-memory MCP servers reproducing the payments incident from a real run: payments
fails, orders and gateway fail because they call it."""

import json
from typing import Any

from fastmcp import FastMCP

from copilot.config import Settings
from copilot.mcp_tools import load_tools
from copilot.nodes.investigators import Deps

SERVICES = ["gateway", "orders", "payments", "inventory"]


def settings(**extra: Any) -> Settings:
    services = [{"name": s, "repo": "acme/shop", "paths": [f"svc/{s}"]} for s in SERVICES]
    return Settings.model_validate({"services": services, **extra})


def servers(failing: bool = True, cpu_busy: str | None = None) -> dict[str, FastMCP]:
    metrics, logs, github, runbook = (FastMCP(n) for n in ("m", "l", "g", "r"))

    @metrics.tool
    async def compare_services(window: str = "5m") -> list[dict]:
        pct = 25.0 if failing else 0.0
        return [
            {
                "service": s,
                "rps": 3.0,
                "error_pct": pct,
                "errors_elevated": failing,
                "cpu_cores_peak": 1.0 if s == cpu_busy else 0.02,
                "cpu_busy": s == cpu_busy,
            }
            for s in SERVICES[:3]
        ]

    @metrics.tool
    async def upstream_errors(window: str = "5m") -> dict:
        if not failing:
            return {"failing_calls": [], "likely_origins": []}
        return {
            "failing_calls": [
                {"caller": "orders", "callee": "payments", "errors_per_second": 1.2},
                {"caller": "gateway", "callee": "orders", "errors_per_second": 1.1},
            ],
            "likely_origins": ["payments"],
        }

    @logs.tool
    async def error_summary(service: str, since_minutes: int = 15) -> dict:
        if not failing:
            return {"service": service, "top_issues": [], "downstream_failures": []}
        if service == "payments":
            return {
                "service": service,
                "top_issues": [{"issue": "ERROR: internal processing error", "count": 150}],
                "downstream_failures": [],
            }
        return {
            "service": service,
            "top_issues": [{"issue": "ERROR: payments returned 500", "count": 150}],
            "downstream_failures": [{"service": "payments", "problem_lines": 150}],
        }

    @github.tool
    async def recent_commits(service: str, since_hours: int = 24) -> dict:
        return {"service": service, "commits": []}

    @runbook.tool
    async def search_runbooks(query: str, k: int = 3) -> dict:
        return {
            "results": [
                {
                    "runbook": "high-error-rate",
                    "section": "Remediation",
                    "content": "Restart the failing dependency, not the caller.",
                }
            ]
        }

    return {"metrics": metrics, "logs": logs, "github": github, "runbook": runbook}


def deps(factory: Any, failing: bool = True, cpu_busy: str | None = None, **extra: Any) -> Deps:
    stack = servers(failing, cpu_busy)

    async def loader(server: str, allow: set[str] | None) -> Any:
        return await load_tools(server, stack[server], allow)

    return Deps(settings=settings(**extra), factory=factory, load_tools=loader)


def finding(service: str | None, confidence: float, tool: str = "t") -> str:
    found = service is not None
    return json.dumps(
        {
            "evidence_found": found,
            "summary": f"evidence points at {service}" if found else "nothing abnormal",
            "suspected_service": service,
            "evidence": [{"tool": tool, "observation": "error ratio 0.25"}] if found else [],
            "confidence": confidence,
        }
    )


def draft(action: str = "restart", target: str | None = "payments") -> str:
    found = action != "none"
    return json.dumps(
        {
            "evidence_found": found,
            "service": target if found else None,
            "category": "error_rate" if found else "unknown",
            "culprit_commit": None,
            "explanation": "payments returns 500s; orders and gateway fail because they call it",
            "confidence": 0.8 if found else 0.1,
            "fix_action": action,
            "fix_target": target if found else None,
            "fix_to_sha": None,
            "fix_replicas": None,
            "fix_rationale": "runbook says restart the failing dependency",
        }
    )
