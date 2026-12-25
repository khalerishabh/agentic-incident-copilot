from collections import Counter
from typing import Any

from copilot.config import LogsIntegration

from ..common import limits
from ..common.errors import InvalidInput
from .backend import ERROR_LEVELS, LogBackend, LogQuery, normalize_level

VALID_LEVELS = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}
TOP_ISSUES = 10


class LogTools:
    """The logic behind each logs MCP tool, independent of transport so it can be tested."""

    def __init__(self, backend: LogBackend, cfg: LogsIntegration) -> None:
        self.backend = backend
        self.cfg = cfg

    async def list_services(self) -> list[str]:
        return await self.backend.services()

    async def error_summary(self, service: str, since_minutes: int = 15) -> dict[str, Any]:
        service = limits.service_name(service)
        since = limits.window(since_minutes, self.cfg.max_window_minutes)
        records = await self.backend.fetch(
            LogQuery(
                since=since, service=service, levels=ERROR_LEVELS, limit=self.cfg.max_scan_lines
            )
        )
        total = await self.backend.count(service, since)
        fields = self.cfg.fields
        counts: Counter[str] = Counter()
        durations: dict[str, list[float]] = {}
        downstream: Counter[str] = Counter()
        first_seen: dict[str, str] = {}
        last_seen: dict[str, str] = {}
        for record in records:
            key = f"{record.level}: {record.message}"
            status = record.extra.get(fields.status)
            if status is not None and str(status) not in record.message:
                key += f" (status {status})"
            counts[key] += 1
            duration = _number(record.extra.get(fields.duration_ms))
            if duration is not None:
                durations.setdefault(key, []).append(duration)
            callee = record.extra.get(fields.upstream)
            if callee and callee != service:
                downstream[str(callee)] += 1
            first_seen.setdefault(key, record.ts.isoformat())
            last_seen[key] = record.ts.isoformat()
        sampled = len(records) >= self.cfg.max_scan_lines
        out: dict[str, Any] = {
            "service": service,
            "window_minutes": since_minutes,
            "total_lines": total,
            "problem_lines": len(records),
            "sampled": sampled,
            "top_issues": [
                {
                    "issue": key,
                    "count": count,
                    **_duration_stats(durations.get(key)),
                    "first_seen": first_seen[key],
                    "last_seen": last_seen[key],
                }
                for key, count in counts.most_common(TOP_ISSUES)
            ],
            "downstream_failures": [
                {"service": name, "problem_lines": count}
                for name, count in downstream.most_common(5)
            ],
            "note": "downstream_failures lists services this one called that failed; when it "
            "is not empty, the problem likely starts in (or beyond) those services",
        }
        if sampled:
            out["sampled_note"] = (
                f"only the most recent {self.cfg.max_scan_lines} problem lines were read: "
                "counts are a lower bound, compare them as proportions"
            )
        return out

    async def search_logs(
        self,
        service: str,
        contains: str = "",
        level: str = "",
        since_minutes: int = 15,
        limit: int = 20,
    ) -> list[dict[str, Any]]:
        service = limits.service_name(service)
        since = limits.window(since_minutes, self.cfg.max_window_minutes)
        levels: tuple[str, ...] = ()
        if level:
            canonical = normalize_level(level)
            if canonical not in VALID_LEVELS:
                raise InvalidInput(f"level must be one of {sorted(VALID_LEVELS)}")
            levels = (canonical,)
        if len(contains) > 200:
            raise InvalidInput("contains must be at most 200 characters")
        records = await self.backend.fetch(
            LogQuery(
                since=since,
                service=service,
                levels=levels,
                contains=contains,
                limit=max(1, min(limit, self.cfg.max_lines)),
            )
        )
        return [r.to_dict() for r in records]

    async def trace_request(self, request_id: str, since_minutes: int = 30) -> list[dict[str, Any]]:
        request_id = limits.request_id(request_id)
        since = limits.window(since_minutes, self.cfg.max_window_minutes)
        records = await self.backend.fetch(
            LogQuery(since=since, request_id=request_id, limit=self.cfg.max_lines)
        )
        return [r.to_dict() for r in records]


def _number(value: Any) -> float | None:
    try:
        return None if value is None else float(value)
    except (TypeError, ValueError):
        return None


def _duration_stats(values: list[float] | None) -> dict[str, float]:
    """How slow the requests behind an issue were: a slow-request warning means little
    without its durations."""
    if not values:
        return {}
    ordered = sorted(values)
    return {
        "p50_duration_ms": round(ordered[len(ordered) // 2], 1),
        "max_duration_ms": round(ordered[-1], 1),
    }
