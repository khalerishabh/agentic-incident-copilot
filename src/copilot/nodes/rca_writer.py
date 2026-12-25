import json
from collections.abc import Awaitable, Callable
from typing import Any

from langchain_core.messages import HumanMessage, SystemMessage

from ..agent import prompts
from ..agent.findings import rca_draft_model
from ..agent.structured import structured_output
from ..state import IncidentState, ProposedFix, RootCause
from .investigators import Deps, reports_json


def incident_brief(state: IncidentState, saturated: dict[str, float] | None = None) -> str:
    alert = state["alert"]
    hits = state.get("runbook_hits", [])
    runbooks = "\n\n".join(f"[{h.runbook} > {h.section}]\n{h.content}" for h in hits)
    cpu = ", ".join(f"{name} ({cores} cores)" for name, cores in sorted((saturated or {}).items()))
    return (
        f"Alert: {alert.name} on {alert.service}. {alert.summary}\n\n"
        f"Investigator reports:\n{reports_json(list(state.get('reports', [])))}\n\n"
        f"Measured now, services at their CPU limit: {cpu or 'none'}\n\n"
        f"Runbook sections:\n{runbooks or '(none found)'}"
    )


async def cpu_saturated(deps: Deps) -> dict[str, float]:
    """Services at their CPU limit right now, from compare_services: a plain tool call, so
    the RCA can be checked against it in code. Empty if metrics are unavailable."""
    try:
        tools = await deps.load_tools("metrics", {"compare_services"})
        rows = json.loads(await tools[0].ainvoke({"window": "5m"}))
    except Exception:
        return {}
    return {
        str(r["service"]): float(r.get("cpu_cores_peak") or 0)
        for r in rows
        if isinstance(r, dict) and r.get("cpu_busy")
    }


def make_rca_writer(deps: Deps) -> Callable[[IncidentState], Awaitable[dict]]:
    async def rca_writer(state: IncidentState) -> dict:
        settings = deps.settings
        saturated = await cpu_saturated(deps)
        schema = rca_draft_model(sorted(settings.service_names), set(saturated))
        messages = [SystemMessage(prompts.RCA), HumanMessage(incident_brief(state, saturated))]
        try:
            draft = await structured_output(
                deps.factory,
                schema,
                messages,
                "Write the root cause and the fix.",
                retries=settings.agents.structured_output_retries,
                think=settings.llm.think_for_analysis,
            )
        except Exception as exc:
            return {
                "root_cause": RootCause(
                    service=None,
                    category="unknown",
                    explanation=f"The RCA writer could not produce a valid result: {exc}",
                    confidence=0.0,
                ),
                "proposed_fix": ProposedFix(action="none", target="", rationale="no RCA"),
            }
        d: dict[str, Any] = draft.value.model_dump()
        params: dict[str, Any] = {}
        if d["fix_action"] == "rollback":
            params["to_sha"] = d["fix_to_sha"]
        if d["fix_action"] == "scale":
            params["replicas"] = d["fix_replicas"]
        return {
            "root_cause": RootCause(
                service=d["service"],
                category=d["category"],
                culprit_commit=d["culprit_commit"],
                explanation=d["explanation"],
                confidence=d["confidence"],
            ),
            "proposed_fix": ProposedFix(
                action=d["fix_action"],
                target=d["fix_target"] or "",
                params=params,
                rationale=d["fix_rationale"],
            ),
            "tokens_used": draft.tokens,
        }

    return rca_writer
