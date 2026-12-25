from typing import Annotated, Any

from fastmcp import FastMCP
from pydantic import Field
from starlette.requests import Request
from starlette.responses import JSONResponse

from copilot.config import settings

from ..common.params import Service, Window
from ..common.runtime import serve
from ..common.server import health_payload, tool_errors
from .prometheus import PrometheusClient
from .tools import MetricTools

cfg = settings.integrations.metrics
client = PrometheusClient(cfg.prometheus)
tools = MetricTools(client, cfg)
mcp = FastMCP("metrics")


@mcp.tool
@tool_errors
async def list_services() -> list[str]:
    """Services that currently report request metrics."""
    return await tools.list_services()


@mcp.tool
@tool_errors
async def compare_services(window: Window = "5m") -> list[dict[str, Any]]:
    """Rate, error percentage, p95 latency, CPU and memory for every service, worst first,
    with flags for what is above its threshold. Start here."""
    return await tools.compare_services(window)


@mcp.tool
@tool_errors
async def service_red(service: Service, window: Window = "5m") -> dict[str, Any]:
    """Rate, error percentage and p50/p95/p99 latency for one service over a window like
    '5m'."""
    return await tools.service_red(service, window)


@mcp.tool
@tool_errors
async def red_timeline(
    service: Service,
    minutes: Annotated[int, Field(description="How far back to look, in MINUTES")] = 30,
    step: Annotated[str, Field(description="Spacing between points, such as '30s' or '1m'")] = "1m",
) -> dict[str, Any]:
    """Rate, error percentage and p95 over time for one service, with hints for when errors
    and latency first rose. Use it to line a problem up with deploys and log events."""
    return await tools.red_timeline(service, minutes, step)


@mcp.tool
@tool_errors
async def resource_usage(service: Service, window: Window = "10m") -> dict[str, Any]:
    """Memory now, memory growth over the window, and CPU cores used by a service."""
    return await tools.resource_usage(service, window)


@mcp.tool
@tool_errors
async def upstream_errors(window: Window = "5m") -> dict[str, Any]:
    """Failing service-to-service calls by caller and callee, worst first, plus the services
    where the failures most likely originate."""
    return await tools.upstream_errors(window)


@mcp.tool
@tool_errors
async def upstream_latency(window: Window = "5m") -> dict[str, Any]:
    """p95 latency of service-to-service calls by caller and callee, slowest first, plus
    the services where slowness most likely originates. Use it when latency is the symptom."""
    return await tools.upstream_latency(window)


@mcp.tool
@tool_errors
async def run_promql(
    query: Annotated[str, Field(description="An instant PromQL query")],
) -> dict[str, Any]:
    """Escape hatch: run an instant PromQL query. Prefer the specific tools; results are capped."""
    return await tools.run_promql(query)


@mcp.custom_route("/healthz", methods=["GET"])
async def healthz(_: Request) -> JSONResponse:
    return JSONResponse({"status": "ok"})


@mcp.custom_route("/readyz", methods=["GET"])
async def readyz(_: Request) -> JSONResponse:
    try:
        await client.ping()
    except Exception as exc:
        return JSONResponse(health_payload("metrics", client.name, exc), status_code=503)
    return JSONResponse(health_payload("metrics", client.name, None))


if __name__ == "__main__":
    serve(mcp, 9102)
