from typing import Any

from . import tracing
from .state import Alert


def thread(incident_id: str) -> dict[str, Any]:
    return {"configurable": {"thread_id": incident_id}}


async def run_investigation(graph: Any, incident_id: str, alert: Alert) -> dict[str, Any]:
    """Run the graph until it stops for approval or ends, inside one trace, and return the
    incident's state. The API and the scripts both start investigations through here."""
    attributes = {
        "session.id": incident_id,
        "alert.name": alert.name,
        "alert.service": alert.service,
    }
    with tracing.span(f"investigate {alert.name} on {alert.service}", "CHAIN", attributes) as span:
        tracing.set_input(span, alert)
        await graph.ainvoke({"incident_id": incident_id, "alert": alert}, thread(incident_id))
        state: dict[str, Any] = (await graph.aget_state(thread(incident_id))).values
        span.set_attribute("incident.tokens_used", int(state.get("tokens_used", 0)))
        span.set_attribute("incident.approval", str(state.get("approval")))
        tracing.set_output(
            span,
            {
                "root_cause": state.get("root_cause"),
                "proposed_fix": state.get("proposed_fix"),
                "approval": state.get("approval"),
            },
        )
    return state
