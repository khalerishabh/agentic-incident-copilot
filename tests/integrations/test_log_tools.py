import json
from datetime import UTC, datetime, timedelta

import pytest

from copilot.config import LogFieldMap, LogsIntegration
from mcp_servers.common.errors import InvalidInput
from mcp_servers.logs.file_backend import FileLogBackend
from mcp_servers.logs.tools import LogTools


def _write(directory, service: str, lines: list[dict]) -> None:
    with (directory / f"{service}.log").open("w") as fh:
        for line in lines:
            fh.write(json.dumps(line) + "\n")


def _line(minutes_ago: float, level: str, msg: str, **extra) -> dict:
    ts = datetime.now(UTC) - timedelta(minutes=minutes_ago)
    return {"ts": ts.isoformat(), "level": level, "msg": msg, **extra}


@pytest.fixture
def tools(tmp_path) -> LogTools:
    _write(
        tmp_path,
        "payments",
        [
            _line(30, "ERROR", "too old"),
            _line(4, "ERROR", "card declined", request_id="r1"),
            _line(3, "ERROR", "card declined", request_id="r2"),
            _line(2, "WARNING", "slow upstream"),
            _line(1, "INFO", "request handled", request_id="r1"),
        ],
    )
    _write(tmp_path, "orders", [_line(4, "INFO", "calling payments", request_id="r1")])
    cfg = LogsIntegration(backend="file", max_lines=3)
    return LogTools(FileLogBackend(tmp_path, LogFieldMap()), cfg)


async def test_error_summary_groups_and_ignores_old_lines(tools):
    out = await tools.error_summary("payments", since_minutes=15)
    assert out["total_lines"] == 4
    assert out["top_issues"][0]["issue"] == "ERROR: card declined"
    assert out["top_issues"][0]["count"] == 2
    assert {i["issue"] for i in out["top_issues"]} == {
        "ERROR: card declined",
        "WARNING: slow upstream",
    }
    assert out["sampled"] is False


async def test_search_respects_cap_and_level(tools):
    assert len(await tools.search_logs("payments", limit=100)) == 3
    warnings = await tools.search_logs("payments", level="warn")
    assert [r["msg"] for r in warnings] == ["slow upstream"]


async def test_trace_follows_request_across_services_in_time_order(tools):
    trace = await tools.trace_request("r1")
    assert [(r["service"], r["msg"]) for r in trace] == [
        ("payments", "card declined"),
        ("orders", "calling payments"),
        ("payments", "request handled"),
    ]


@pytest.mark.parametrize(
    "call",
    [
        lambda t: t.search_logs("../etc/passwd"),
        lambda t: t.search_logs("payments", level="LOUD"),
        lambda t: t.error_summary("payments", since_minutes=0),
        lambda t: t.trace_request("r1; drop"),
    ],
)
async def test_bad_input_is_rejected_before_the_backend(tools, call):
    with pytest.raises(InvalidInput):
        await call(tools)


async def test_error_summary_names_failing_downstream_services(tmp_path):
    _write(
        tmp_path,
        "gateway",
        [
            _line(3, "ERROR", "orders returned 500", upstream="orders"),
            _line(2, "ERROR", "orders returned 500", upstream="orders"),
            _line(1, "ERROR", "call to inventory failed", upstream="inventory"),
            _line(1, "WARNING", "request handled", status=500),
        ],
    )
    tools = LogTools(FileLogBackend(tmp_path, LogFieldMap()), LogsIntegration(backend="file"))
    out = await tools.error_summary("gateway", since_minutes=15)
    assert out["downstream_failures"] == [
        {"service": "orders", "problem_lines": 2},
        {"service": "inventory", "problem_lines": 1},
    ]


async def test_downstream_failures_is_empty_where_the_problem_starts(tools):
    out = await tools.error_summary("payments", since_minutes=15)
    assert out["downstream_failures"] == []


async def test_slow_requests_are_told_apart_from_failed_ones_with_their_durations(tmp_path):
    _write(
        tmp_path,
        "orders",
        [
            _line(3, "WARNING", "request handled", status=200, duration_ms=1250.0),
            _line(2, "WARNING", "request handled", status=200, duration_ms=1300.0),
            _line(2, "WARNING", "request handled", status=200, duration_ms=1210.5),
            _line(1, "WARNING", "request handled", status=500, duration_ms=12.0),
            _line(1, "ERROR", "payments returned 500", status=500, upstream="payments"),
        ],
    )
    tools = LogTools(FileLogBackend(tmp_path, LogFieldMap()), LogsIntegration(backend="file"))
    issues = {i["issue"]: i for i in (await tools.error_summary("orders", 15))["top_issues"]}
    slow = issues["WARNING: request handled (status 200)"]
    assert slow["count"] == 3
    assert slow["p50_duration_ms"] == 1250.0 and slow["max_duration_ms"] == 1300.0
    assert issues["WARNING: request handled (status 500)"]["count"] == 1
    assert "ERROR: payments returned 500" in issues


async def test_counts_cut_off_at_the_scan_limit_say_so(tmp_path):
    _write(tmp_path, "orders", [_line(1, "ERROR", "boom") for _ in range(120)])
    cfg = LogsIntegration(backend="file", max_scan_lines=100)
    out = await LogTools(FileLogBackend(tmp_path, LogFieldMap()), cfg).error_summary("orders")
    assert out["sampled"] is True
    assert "lower bound" in out["sampled_note"]
