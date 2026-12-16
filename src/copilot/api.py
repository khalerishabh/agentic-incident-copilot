import asyncio
import contextlib
import logging
import time
from contextlib import asynccontextmanager
from typing import Any

import psycopg
from fastapi import FastAPI, HTTPException, Response
from fastapi.responses import JSONResponse
from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver
from langgraph.types import Command
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest
from pydantic import BaseModel

from . import tracing
from .alerts import alert_from_group, incident_id_for
from .checkpointing import serializer
from .config import settings
from .graph import build_graph
from .incident_queue import IncidentQueue
from .investigation import run_investigation, thread
from .state import Alert
from .telemetry import (
    APPROVALS,
    INCIDENT_ERRORS,
    INCIDENTS,
    INCIDENTS_ACTIVE,
    INCIDENTS_SKIPPED,
    INVESTIGATION_SECONDS,
    incident_id_var,
    setup_logging,
)

setup_logging()
log = logging.getLogger("copilot")


@asynccontextmanager
async def lifespan(app: FastAPI):
    traced = tracing.setup(settings.tracing)
    db_url = settings.postgres_url.get_secret_value()
    async with AsyncPostgresSaver.from_conn_string(db_url, serde=serializer()) as saver:
        await saver.setup()
        app.state.graph = build_graph(checkpointer=saver)
        app.state.queue = IncidentQueue(settings.queue.max_pending)
        worker = asyncio.create_task(app.state.queue.work(_investigate))
        log.info(
            "copilot started",
            extra={
                "fields": {
                    "environment": settings.environment,
                    "services": sorted(settings.service_names),
                    "dry_run": settings.guardrails.dry_run,
                    "model": settings.llm.model,
                    "tracing": settings.tracing.otlp_endpoint if traced else "off",
                }
            },
        )
        try:
            yield
        finally:
            worker.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker
            tracing.shutdown()


app = FastAPI(title="incident-copilot", lifespan=lifespan)


async def _investigate(incident_id: str, alert: Alert) -> None:
    token = incident_id_var.set(incident_id)
    INCIDENTS_ACTIVE.inc()
    started = time.perf_counter()
    try:
        log.info(
            "investigation started",
            extra={"fields": {"alert": alert.name, "service": alert.service}},
        )
        state = await run_investigation(app.state.graph, incident_id, alert)
        INVESTIGATION_SECONDS.observe(time.perf_counter() - started)
        fix = state.get("proposed_fix")
        log.info(
            "investigation finished",
            extra={
                "fields": {
                    "approval": state.get("approval"),
                    "fix": f"{fix.action} {fix.target}" if fix else None,
                    "tokens": state.get("tokens_used", 0),
                    "seconds": round(time.perf_counter() - started, 1),
                }
            },
        )
    except Exception:
        INCIDENT_ERRORS.labels("investigation").inc()
        log.exception("investigation failed")
    finally:
        INCIDENTS_ACTIVE.dec()
        incident_id_var.reset(token)


@app.get("/healthz")
async def healthz() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/readyz")
async def readyz() -> JSONResponse:
    try:
        async with await psycopg.AsyncConnection.connect(
            settings.postgres_url.get_secret_value(), connect_timeout=2
        ) as conn:
            await conn.execute("SELECT 1")
    except Exception as exc:
        return JSONResponse(
            {"status": "unavailable", "postgres": type(exc).__name__}, status_code=503
        )
    return JSONResponse({"status": "ready"})


@app.get("/metrics")
async def metrics() -> Response:
    return Response(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.post("/alerts")
async def receive_alertmanager(payload: dict[str, Any]) -> dict[str, Any]:
    firing = [a for a in payload.get("alerts", []) if a.get("status") == "firing"]
    if not firing:
        return {"queued": [], "skipped": []}
    alert = alert_from_group(firing)
    incident_id = incident_id_for(payload.get("groupKey"), alert)
    snap = await app.state.graph.aget_state(thread(incident_id))
    outcome = "known" if snap.values else app.state.queue.offer(incident_id, alert)
    if outcome == "queued":
        INCIDENTS.labels(alert.name).inc()
        log.info(
            "incident queued",
            extra={
                "fields": {"incident": incident_id, "alert": alert.name, "service": alert.service}
            },
        )
        return {"queued": [incident_id], "skipped": []}
    INCIDENTS_SKIPPED.labels(outcome).inc()
    return {"queued": [], "skipped": [{"incident_id": incident_id, "reason": outcome}]}


@app.get("/queue")
async def queue_status() -> dict[str, Any]:
    queue: IncidentQueue = app.state.queue
    return {"running": queue.running, "waiting": queue.waiting}


@app.get("/incidents/{incident_id}")
async def get_incident(incident_id: str) -> dict[str, Any]:
    snap = await app.state.graph.aget_state(thread(incident_id))
    if not snap.values:
        raise HTTPException(404, "unknown incident")
    return {
        "state": snap.values,
        "waiting_on": list(snap.next),
        "interrupts": [i.value for t in snap.tasks for i in t.interrupts],
    }


class Decision(BaseModel):
    approved: bool
    reviewer: str
    note: str = ""


@app.post("/incidents/{incident_id}/decision")
async def decide(incident_id: str, decision: Decision) -> dict[str, Any]:
    snap = await app.state.graph.aget_state(thread(incident_id))
    if "approval" not in snap.next:
        raise HTTPException(409, "incident is not waiting for approval")
    token = incident_id_var.set(incident_id)
    attributes = {"session.id": incident_id, "decision.approved": decision.approved}
    try:
        with tracing.span("decision", "CHAIN", attributes) as span:
            tracing.set_input(span, decision)
            result = await app.state.graph.ainvoke(
                Command(resume=decision.model_dump()), thread(incident_id)
            )
            tracing.set_output(span, result.get("execution_result"))
    except Exception as exc:
        INCIDENT_ERRORS.labels("execution").inc()
        log.exception("resume after decision failed")
        raise HTTPException(500, "failed to apply decision") from exc
    finally:
        incident_id_var.reset(token)
    outcome = result.get("approval", "unknown")
    APPROVALS.labels(outcome).inc()
    log.info(
        "decision applied",
        extra={
            "fields": {
                "reviewer": decision.reviewer,
                "outcome": outcome,
                "execution_result": result.get("execution_result"),
            }
        },
    )
    return {"approval": outcome, "execution_result": result.get("execution_result")}
