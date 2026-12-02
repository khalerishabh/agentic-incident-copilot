from collections.abc import Callable

from ..state import AgentName, IncidentState
from .investigators import Deps

ORDER: list[AgentName] = ["metrics", "logs", "code"]


def make_supervisor(deps: Deps) -> Callable[[IncidentState], dict]:
    def supervisor(state: IncidentState) -> dict:
        """Plan the investigation. Agents run in sequence, cheapest and most reliable first,
        so each one can build on the last: on one GPU, parallel agents would queue anyway.
        The code agent is skipped when no service has a repository configured."""
        plan = [a for a in ORDER if a in deps.settings.agents_enabled]
        if not any(s.repo for s in deps.settings.services) and "code" in plan:
            plan.remove("code")
        return {"plan": plan, "approval": "pending", "reports": [], "tokens_used": 0}

    return supervisor
