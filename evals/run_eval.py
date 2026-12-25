"""Run injected incidents against the live stack and score each model.

    docker compose up -d --build --wait
    docker compose stop copilot
    python -m evals.run_eval --models qwen3:8b llama3.1:8b

For each incident: clear every fault and wait for alerts to clear, wait a quiet period so
the agents' look-back window holds only this incident, inject the fault, wait for one of
its alerts to fire, then investigate it once with each model (alternating which goes
first) and score the result. Every investigation is written to rows.jsonl as soon as it
finishes, and summary.md is written at the end (python -m evals.report rebuilds it).

The copilot container must be stopped: it would investigate the same alerts on the same
GPU and slow both down. With tracing enabled, every eval run also appears in Phoenix.
"""

import argparse
import asyncio
import dataclasses
import json
import os
import subprocess
import sys
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx
import yaml
from langgraph.checkpoint.memory import InMemorySaver

from copilot import tracing
from copilot.alerts import alert_from_group, window_minutes
from copilot.checkpointing import serializer
from copilot.config import Settings, settings
from copilot.graph import build_graph, default_deps
from copilot.investigation import run_investigation
from copilot.llm import OllamaFactory
from copilot.state import Alert
from demo.common.chaos import SUPPORTED_FAULTS
from mcp_servers.common.runtime import run

from .collect import SpanCollector
from .report import write_summary
from .scoring import Grounding, grounding, numbers_grounding, score

INCIDENTS = Path(__file__).with_name("incidents.yaml")
RESULTS = Path(__file__).with_name("results")
ROOT = Path(__file__).resolve().parents[1]
PORTS = {"gateway": 8000, "orders": 8001, "payments": 8002, "inventory": 8003}


def load_incidents(ids: list[str] | None = None) -> list[dict[str, Any]]:
    incidents = yaml.safe_load(INCIDENTS.read_text())
    if ids:
        known = {i["id"] for i in incidents}
        if unknown := set(ids) - known:
            raise SystemExit(f"unknown incidents: {sorted(unknown)}; known: {sorted(known)}")
        incidents = [i for i in incidents if i["id"] in ids]
    return incidents


class Stack:
    """The demo services' fault injection and Prometheus's view of the alerts."""

    def __init__(self, http: httpx.AsyncClient, demo_host: str, prometheus_url: str) -> None:
        self.http = http
        self.demo_host = demo_host
        self.prometheus = prometheus_url.rstrip("/")
        self.headers = {"x-chaos-token": os.getenv("CHAOS_ADMIN_TOKEN", "change-me")}

    def _chaos(self, service: str, fault: str) -> str:
        return f"http://{self.demo_host}:{PORTS[service]}/chaos/{fault}"

    async def clear_faults(self) -> None:
        """Turn every fault off. A service burning CPU can be too busy to answer for a
        while, so each is retried, and restarted as a last resort."""
        for service in PORTS:
            if not await self._clear(service):
                _say(f"{service} is not answering; restarting its container")
                await self._restart(service)

    async def _clear(self, service: str, attempts: int = 3) -> bool:
        for _ in range(attempts):
            try:
                for fault in SUPPORTED_FAULTS:
                    await self.http.delete(
                        self._chaos(service, fault), headers=self.headers, timeout=30
                    )
                return True
            except httpx.HTTPError:
                await asyncio.sleep(5)
        return False

    async def _restart(self, service: str) -> None:
        try:
            await asyncio.to_thread(
                subprocess.run, ["docker", "compose", "restart", service], cwd=ROOT, check=False
            )
        except FileNotFoundError:
            _say("docker is not on PATH; restart the service yourself")
            return
        health = f"http://{self.demo_host}:{PORTS[service]}/healthz"

        async def up() -> bool:
            try:
                return (await self.http.get(health, timeout=5)).status_code == 200
            except httpx.HTTPError:
                return False

        await wait_for(up, 120)

    async def inject(self, spec: dict[str, Any]) -> None:
        resp = await self.http.post(
            self._chaos(spec["service"], spec["fault"]),
            json=spec.get("params") or None,
            headers=self.headers,
        )
        resp.raise_for_status()

    async def alerts(self) -> list[dict[str, Any]]:
        resp = await self.http.get(f"{self.prometheus}/api/v1/alerts")
        resp.raise_for_status()
        return list(resp.json()["data"]["alerts"])

    async def traffic(self) -> dict[str, float]:
        """Requests per second each service is handling, from Prometheus."""
        query = "sum by (service) (rate(http_requests_total[1m]))"
        resp = await self.http.get(f"{self.prometheus}/api/v1/query", params={"query": query})
        resp.raise_for_status()
        return {
            r["metric"].get("service", "?"): round(float(r["value"][1]), 2)
            for r in resp.json()["data"]["result"]
        }

    async def firing(self, names: set[str]) -> list[dict[str, Any]]:
        return [
            a
            for a in await self.alerts()
            if a.get("state") == "firing" and a["labels"].get("alertname") in names
        ]


async def wait_for(check: Any, timeout: float, every: float = 5.0) -> Any:
    deadline = time.monotonic() + timeout
    while True:
        result = await check()
        if result or time.monotonic() >= deadline:
            return result
        await asyncio.sleep(every)


async def tracing_reachable(http: httpx.AsyncClient) -> bool:
    """Export to the trace backend only if it answers; otherwise every run would log
    export failures and wait for retries. The eval's own checks do not need it."""
    if not settings.tracing.enabled:
        return False
    parts = urlsplit(settings.tracing.otlp_endpoint)
    try:
        await http.get(f"{parts.scheme}://{parts.netloc}/", timeout=3)
        return True
    except httpx.HTTPError:
        _say(f"tracing is on but {parts.netloc} is not answering; runs will not be exported")
        return False


async def preflight(http: httpx.AsyncClient, models: list[str], allow_copilot: bool) -> None:
    problems: list[str] = []
    prom = settings.integrations.metrics.prometheus.url
    try:
        (await http.get(f"{prom}/-/ready")).raise_for_status()
    except httpx.HTTPError as exc:
        problems.append(f"Prometheus at {prom} is not ready ({exc}). Start the stack.")
    try:
        tags = (await http.get(f"{settings.llm.base_url}/api/tags")).json()
        have = {m["name"] for m in tags.get("models", [])}
        for model in models:
            if model not in have and f"{model}:latest" not in have:
                problems.append(f"Ollama has no {model}: run ollama pull {model}")
    except httpx.HTTPError as exc:
        problems.append(f"Ollama at {settings.llm.base_url} is not reachable ({exc}).")
    if not allow_copilot:
        try:
            await http.get("http://localhost:8080/healthz", timeout=2)
            problems.append(
                "The copilot container is running and would investigate the same alerts "
                "on the same GPU: docker compose stop copilot (or pass --allow-copilot)."
            )
        except httpx.HTTPError:
            pass
    tools = default_deps().load_tools
    for server in ("metrics", "logs", "github", "runbook"):
        try:
            await tools(server, None)
        except Exception as exc:
            problems.append(f"MCP server {server} is not reachable ({type(exc).__name__}).")
    if problems:
        raise SystemExit("Not ready:\n- " + "\n- ".join(problems))


async def ensure_traffic(stack: Stack) -> None:
    """Every service must be handling requests, or no alert can fire. Faults left on by
    an interrupted run are cleared first; a service still idle after that is restarted
    once, since a demo service wedged by an earlier fault looks up but serves nothing."""
    await stack.clear_faults()
    for attempt in range(2):
        try:
            rates = await stack.traffic()
        except httpx.HTTPError:
            rates = {}
        idle = sorted(set(PORTS) - {svc for svc, rps in rates.items() if rps > 0})
        if not idle:
            return
        if attempt == 0:
            _say(f"no traffic on {', '.join(idle)} ({rates}); restarting them")
            for service in idle:
                await stack._restart(service)
            await asyncio.sleep(90)
    raise SystemExit(
        f"Not ready:\n- still no traffic on {', '.join(idle)} (requests/s: {rates}). "
        "Is the load generator running? docker compose up -d loadgen"
    )


def model_settings(model: str) -> Settings:
    return settings.model_copy(update={"llm": settings.llm.model_copy(update={"model": model})})


async def warm_up(factory: OllamaFactory) -> float:
    """Load the model before timing it: switching models on one GPU unloads the other,
    and the first call would otherwise include loading the weights."""
    started = time.perf_counter()
    await factory.chat().ainvoke("Reply with OK.")
    return round(time.perf_counter() - started, 1)


async def investigate(
    model: str,
    incident: dict[str, Any],
    alert: Alert,
    collector: SpanCollector,
    run_id: str,
    repeat: int,
) -> dict[str, Any]:
    cfg = model_settings(model)
    factory = OllamaFactory(cfg.llm)
    deps = dataclasses.replace(default_deps(), settings=cfg, factory=factory)
    graph = build_graph(checkpointer=InMemorySaver(serde=serializer()), deps=deps)
    row: dict[str, Any] = {
        "run_id": run_id,
        "incident": incident["id"],
        "repeat": repeat,
        "model": model,
        "alert": alert.model_dump(),
        "truth": incident["truth"],
        "window_minutes": window_minutes(alert, cfg.agents.lookback_minutes),
    }
    row["warmup_seconds"] = await warm_up(factory)
    collector.clear()
    attributes = {"eval.run_id": run_id, "eval.incident": incident["id"], "eval.model": model}
    started = time.perf_counter()
    try:
        with tracing.span(f"eval {incident['id']} {model}", "CHAIN", attributes):
            state = await run_investigation(
                graph, f"eval-{run_id}-{incident['id']}-{repeat}-{model}", alert
            )
    except Exception as exc:
        row.update(error=f"{type(exc).__name__}: {exc}", seconds=time.perf_counter() - started)
        return row
    row["seconds"] = round(time.perf_counter() - started, 1)
    return {**row, **assess(state, incident, alert, collector, row["window_minutes"])}


def assess(
    state: dict[str, Any],
    incident: dict[str, Any],
    alert: Alert,
    collector: SpanCollector,
    window: int,
) -> dict[str, Any]:
    rc, fix = state.get("root_cause"), state.get("proposed_fix")
    rc_d = rc.model_dump() if rc else None
    fix_d = fix.model_dump() if fix else None
    steps = collector.by_agent()
    context = f"{alert.model_dump_json()} {window} 5"
    total = Grounding()
    agents = []
    all_tool_texts: list[str] = []
    for r in state.get("reports", []):
        agent_steps = steps.get(f"{r.agent}_agent")
        tools = agent_steps.tools if agent_steps else []
        texts = [f"{t.input} {t.output}" for t in tools]
        all_tool_texts += texts
        g = grounding(
            [e.model_dump() for e in r.evidence], {t.tool for t in tools if t.ok}, texts, context
        )
        total.add(g)
        llm = agent_steps.llm_seconds if agent_steps else []
        agents.append(
            {
                "agent": r.agent,
                "status": r.status,
                "stopped": r.stopped,
                "suspected_service": r.suspected_service,
                "confidence": r.confidence,
                "steps": r.steps,
                "tool_calls": r.tool_calls,
                "tool_failures": r.tool_failures,
                "tools_used": [t.tool for t in tools],
                "tool_results": [
                    {"tool": t.tool, "input": t.input, "output": t.output[:3000]} for t in tools
                ],
                "tokens": r.tokens,
                "seconds": r.seconds,
                "llm_seconds": [round(x, 2) for x in llm],
                "error": r.error,
                "grounding": dataclasses.asdict(g),
            }
        )
    rca_g = numbers_grounding(rc.explanation if rc else "", [*all_tool_texts, context])
    return {
        "root_cause": rc_d,
        "fix": fix_d,
        "approval": state.get("approval"),
        "tokens": state.get("tokens_used", 0),
        "score": score(rc_d, fix_d, incident["truth"], incident["fixes"]).as_dict(),
        "agents": agents,
        "grounding": dataclasses.asdict(total),
        "rca_grounding": dataclasses.asdict(rca_g),
    }


def _say(message: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {message}", flush=True)


async def main() -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    p.add_argument("--models", nargs="+", default=[settings.llm.model])
    p.add_argument("--incidents", nargs="*", help="incident ids (default: all)")
    p.add_argument("--repeats", type=int, default=1)
    p.add_argument("--quiet", type=int, default=300, help="seconds with no faults first")
    p.add_argument("--alert-timeout", type=int, default=300)
    p.add_argument("--settle-timeout", type=int, default=600)
    p.add_argument("--demo-host", default="localhost")
    p.add_argument("--allow-copilot", action="store_true")
    args = p.parse_args()

    incidents = load_incidents(args.incidents)
    run_id = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    out = RESULTS / run_id
    out.mkdir(parents=True, exist_ok=True)
    rows_path = out / "rows.jsonl"

    collector = SpanCollector()
    prom = settings.integrations.metrics.prometheus.url
    async with httpx.AsyncClient(timeout=15) as http:
        await preflight(http, args.models, args.allow_copilot)
        tracing.setup(
            settings.tracing.model_copy(update={"capture_content": True}),
            collector,
            export=await tracing_reachable(http),
        )
        stack = Stack(http, args.demo_host, prom)
        await ensure_traffic(stack)
        _say(f"run {run_id}: {len(incidents)} incidents x {args.models} x {args.repeats}")
        try:
            order = 0
            for repeat in range(args.repeats):
                for incident in incidents:
                    try:
                        await run_incident(stack, incident, args, collector, run_id, repeat, order)
                    except Exception as exc:
                        _say(f"{incident['id']}: failed: {type(exc).__name__}: {exc}")
                        _append(
                            rows_path,
                            {
                                "run_id": run_id,
                                "incident": incident["id"],
                                "repeat": repeat,
                                "model": None,
                                "error": f"{type(exc).__name__}: {exc}",
                            },
                        )
                    order += 1
        finally:
            try:
                await stack.clear_faults()
            except Exception as exc:
                _say(f"could not clear faults: {exc}; run python -m demo.inject disable ...")
            tracing.shutdown()
            summary = write_summary(rows_path)
            print("\n" + summary)
            print(f"\nresults: {out}")
    return 0


async def run_incident(
    stack: Stack,
    incident: dict[str, Any],
    args: argparse.Namespace,
    collector: SpanCollector,
    run_id: str,
    repeat: int,
    order: int,
) -> None:
    rows_path = RESULTS / run_id / "rows.jsonl"
    await stack.clear_faults()
    _say(f"{incident['id']}: waiting for alerts to clear")
    if not await wait_for(lambda: _no_alerts(stack), args.settle_timeout, every=10):
        _say("alerts did not clear; continuing anyway")
    _say(f"{incident['id']}: quiet for {args.quiet}s")
    await asyncio.sleep(args.quiet)
    await stack.inject(incident["inject"])
    _say(f"{incident['id']}: injected {incident['inject']}, waiting for alert")
    names = set(incident["alerts"])
    firing = await wait_for(lambda: stack.firing(names), args.alert_timeout)
    if not firing:
        try:
            rates = await stack.traffic()
        except httpx.HTTPError:
            rates = {}
        pending = [
            f"{a['labels'].get('alertname')}/{a['labels'].get('service')}:{a.get('state')}"
            for a in await stack.alerts()
        ]
        error = (
            f"none of {sorted(names)} fired within {args.alert_timeout}s; "
            f"requests/s {rates or 'none'}; alerts {pending or 'none'}"
        )
        _say(f"{incident['id']}: {error}")
        _append(
            rows_path,
            {
                "run_id": run_id,
                "incident": incident["id"],
                "repeat": repeat,
                "model": None,
                "error": error,
            },
        )
        return
    first = min(firing, key=lambda a: a.get("activeAt", ""))
    name = first["labels"]["alertname"]
    alert = alert_from_group([a for a in firing if a["labels"].get("alertname") == name])
    _say(f"{incident['id']}: {alert.name} on {alert.service}. {alert.summary}")
    models = args.models if order % 2 == 0 else list(reversed(args.models))
    for model in models:
        row = await investigate(model, incident, alert, collector, run_id, repeat)
        _append(rows_path, row)
        _say(_line(row))


async def _no_alerts(stack: Stack) -> bool:
    return not [a for a in await stack.alerts() if a.get("state") in ("firing", "pending")]


def _append(path: Path, row: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps(row, default=str) + "\n")


def _line(row: dict[str, Any]) -> str:
    if row.get("error"):
        return f"  {row['model']}: ERROR {row['error']}"
    rc, fix, s = row.get("root_cause") or {}, row.get("fix") or {}, row["score"]
    verdict = "correct" if s["fully_correct"] else "wrong"
    g = row["grounding"]
    return (
        f"  {row['model']}: {rc.get('service')}/{rc.get('category')} -> "
        f"{fix.get('action')} {fix.get('target')} [{verdict}] {row['seconds']}s "
        f"{row['tokens']} tokens, numbers grounded {g['numbers_grounded']}/{g['numbers']}"
    )


if __name__ == "__main__":
    sys.exit(run(main()))
