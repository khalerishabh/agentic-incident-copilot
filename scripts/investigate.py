"""Run a whole investigation against the live stack and local model, and print what each
agent concluded, the runbook sections found, and the proposed root cause and fix.

    python scripts/investigate.py HighErrorRate gateway "5xx rate above 5%"

Inject a fault first (python -m demo.inject ...) and wait about 90 seconds. Nothing is
executed: the run stops at the approval step, and is not saved. With tracing enabled
(COPILOT_TRACING__ENABLED=true), the run also appears in Phoenix at http://localhost:6006.
"""

import sys
import time

from langgraph.checkpoint.memory import InMemorySaver

from copilot import tracing
from copilot.checkpointing import serializer
from copilot.config import settings
from copilot.graph import build_graph
from copilot.investigation import run_investigation
from copilot.state import Alert
from mcp_servers.common.runtime import run


async def main() -> int:
    if len(sys.argv) < 3:
        print(__doc__)
        return 2
    alert = Alert(name=sys.argv[1], service=sys.argv[2], summary=" ".join(sys.argv[3:]))
    graph = build_graph(checkpointer=InMemorySaver(serde=serializer()))
    traced = tracing.setup(settings.tracing)
    started = time.perf_counter()
    try:
        state = await run_investigation(graph, f"script-{int(time.time())}", alert)
    finally:
        tracing.shutdown()
    total = time.perf_counter() - started

    print(f"Alert: {alert.name} on {alert.service}\n")
    for r in state.get("reports", []):
        head = f"[{r.agent}] {r.status}, {r.steps} steps, {r.tool_calls} tool calls"
        print(f"{head} ({r.tool_failures} failed), {r.tokens} tokens, {r.seconds}s")
        if r.error:
            print(f"  error: {r.error}")
        if r.status == "ok":
            target = r.suspected_service or "nothing found"
            print(f"  -> {target} (confidence {r.confidence:.2f}): {r.summary}")
            for e in r.evidence:
                print(f"     - {e.tool}: {e.observation}")
        print()
    for h in state.get("runbook_hits", []):
        print(f"[runbook] {h.runbook} > {h.section}")
    rc, fix = state.get("root_cause"), state.get("proposed_fix")
    if rc:
        print(f"\nROOT CAUSE: {rc.service} / {rc.category} (confidence {rc.confidence:.2f})")
        print(f"  {rc.explanation}")
    if fix:
        print(f"FIX: {fix.action} {fix.target} {fix.params or ''}".rstrip())
        print(f"  {fix.rationale}")
    print(
        f"\napproval: {state.get('approval')}, total {state.get('tokens_used', 0)} tokens, "
        f"{total:.0f}s"
    )
    if traced:
        print(f"trace sent to {settings.tracing.otlp_endpoint}")
    return 0


if __name__ == "__main__":
    sys.exit(run(main()))
