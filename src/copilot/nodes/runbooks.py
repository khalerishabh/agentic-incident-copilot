import json
from collections.abc import Awaitable, Callable

from ..state import IncidentState, RunbookHit
from .investigators import Deps, leading_suspect

MAX_SECTION_CHARS = 800


def runbook_query(state: IncidentState) -> str:
    """Search with what was actually observed, not just the alert name: symptoms in the
    findings match runbook wording far better."""
    alert = state["alert"]
    parts = [alert.name, alert.summary]
    suspect = leading_suspect(list(state.get("reports", [])))
    if suspect:
        parts.append(suspect.summary)
    return " ".join(p for p in parts if p)[:480]


def make_runbook_lookup(deps: Deps) -> Callable[[IncidentState], Awaitable[dict]]:
    async def runbook_lookup(state: IncidentState) -> dict:
        """A plain search, no LLM: picking a query is not worth a model call."""
        try:
            tools = await deps.load_tools("runbook", {"search_runbooks"})
            raw = await tools[0].ainvoke({"query": runbook_query(state), "k": 3})
            results = json.loads(raw).get("results", [])
        except Exception:
            return {"runbook_hits": []}
        hits = [
            RunbookHit(
                runbook=r["runbook"],
                section=r.get("section", ""),
                content=str(r.get("content", ""))[:MAX_SECTION_CHARS],
            )
            for r in results
        ]
        return {"runbook_hits": hits}

    return runbook_lookup
