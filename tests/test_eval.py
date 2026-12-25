import json
from datetime import UTC, datetime, timedelta

from langgraph.checkpoint.memory import InMemorySaver

from copilot import tracing
from copilot.alerts import alert_from_group, window_minutes
from copilot.checkpointing import serializer
from copilot.config import TracingConfig
from copilot.graph import build_graph
from copilot.investigation import run_investigation
from copilot.state import Alert
from evals.collect import SpanCollector
from evals.report import render
from evals.run_eval import assess, load_incidents
from evals.scoring import grounding, is_grounded, known_numbers, numbers_in, score

from .agent.fake_stack import deps, draft, finding
from .agent.scripted import ScriptedFactory, answer, call

TRUTH = {"service": "payments", "category": "error_rate", "culprit_commit": None}


def test_incident_catalog_is_complete():
    for inc in load_incidents():
        assert {"id", "inject", "alerts", "truth", "fixes"} <= set(inc)
        assert inc["truth"]["service"] == inc["inject"]["service"]


def test_score_needs_the_right_fix_on_the_right_service():
    rc = {"service": "payments", "category": "error_rate", "culprit_commit": None}
    good = score(rc, {"action": "restart", "target": "payments"}, TRUTH, ["restart"])
    assert good.fully_correct
    wrong_target = score(rc, {"action": "restart", "target": "gateway"}, TRUTH, ["restart"])
    assert wrong_target.diagnosis_correct and not wrong_target.fully_correct
    assert not score(None, None, TRUTH, ["restart"]).service_correct


def test_numbers_in_prose_skip_names_and_timestamps():
    text = "p95 hit 1.2s, 5xx at 40.0% since 2026-12-15T20:10:42.297000+00:00 over 2,000 lines"
    assert numbers_in(text) == ["1.2", "40.0", "2000"]


def test_numbers_match_at_the_precision_written_and_across_ratio_and_percent():
    known = known_numbers(['{"error_pct":39.99,"rps":4.982}'])
    assert is_grounded("40.0", known)
    assert is_grounded("0.40", known)
    assert is_grounded("4.98", known)
    assert is_grounded("1202.6", known_numbers(['{"p95_seconds":1.2026}']))
    assert not is_grounded("0.3", known)


def test_grounding_flags_invented_numbers_and_uncalled_tools():
    g = grounding(
        [
            {"tool": "compare_services", "observation": "payments error_pct 40.0"},
            {"tool": "service_red", "observation": "p99 was 7.5 seconds"},
        ],
        called_tools={"compare_services"},
        tool_texts=['{"service":"payments","error_pct":40.0}'],
        context="",
    )
    assert (g.evidence, g.evidence_tool_called) == (2, 1)
    assert (g.numbers, g.numbers_grounded) == (2, 1)
    assert any("7.5" in u for u in g.ungrounded)
    assert any("service_red" in u for u in g.ungrounded)


def test_window_starts_a_few_minutes_before_the_alert():
    now = datetime(2026, 12, 15, 20, 30, tzinfo=UTC)
    started = (now - timedelta(minutes=2)).isoformat()
    assert window_minutes(Alert(name="a", service="s", starts_at=started), 15, now) == 7
    old = (now - timedelta(hours=3)).isoformat()
    assert window_minutes(Alert(name="a", service="s", starts_at=old), 15, now) == 15
    assert window_minutes(Alert(name="a", service="s"), 15, now) == 15


def test_prometheus_alerts_are_grouped_like_alertmanager_ones():
    firing = [
        {"labels": {"alertname": "HighErrorRate", "service": "gateway"}, "activeAt": "t2"},
        {"labels": {"alertname": "HighErrorRate", "service": "payments"}, "activeAt": "t1"},
    ]
    alert = alert_from_group(firing)
    assert alert.service == "payments" and alert.starts_at == "t1"
    assert alert.summary.endswith("Also firing on: gateway.")


async def test_an_investigation_is_scored_from_its_own_trace():
    collector = SpanCollector()
    tracing.setup(TracingConfig(enabled=True), collector)
    try:
        factory = ScriptedFactory(
            call("compare_services", "a", window="5m"),
            answer("payments is the likely origin"),
            answer(finding("payments", 0.8, "compare_services")),
            call("error_summary", "c", service="payments", since_minutes=15),
            answer("payments logs internal processing errors"),
            answer(finding("payments", 0.85, "error_summary")),
            call("recent_commits", "d", service="payments", since_hours=24),
            answer("no recent commits"),
            answer(finding(None, 0.1)),
            answer(draft("restart", "payments")),
        )
        graph = build_graph(checkpointer=InMemorySaver(serde=serializer()), deps=deps(factory))
        alert = Alert(name="HighErrorRate", service="gateway", summary="5xx above 5%")
        state = await run_investigation(graph, "eval-1", alert)
        incident = {"id": "inc-001", "truth": TRUTH, "fixes": ["restart"]}
        result = assess(state, incident, alert, collector, window=15)
    finally:
        tracing.shutdown()

    assert result["score"]["fully_correct"]
    agents = {a["agent"]: a for a in result["agents"]}
    assert agents["metrics"]["tools_used"] == ["compare_services"]
    assert agents["metrics"]["grounding"]["numbers_grounded"] == 1
    assert agents["logs"]["grounding"]["evidence_tool_called"] == 1
    assert agents["metrics"]["tool_results"][0]["tool"] == "compare_services"
    assert '"error_pct":25.0' in agents["metrics"]["tool_results"][0]["output"]


def test_report_compares_models_and_lists_ungrounded_claims():
    def row(model: str, correct: bool, ungrounded: list[str]) -> dict:
        return {
            "incident": "inc-001",
            "model": model,
            "truth": TRUTH,
            "seconds": 30.0,
            "tokens": 19000,
            "root_cause": {"service": "payments", "category": "error_rate"},
            "fix": {"action": "restart", "target": "payments"},
            "score": {
                "service_correct": True,
                "category_correct": correct,
                "commit_correct": True,
                "fix_correct": True,
                "diagnosis_correct": correct,
                "fully_correct": correct,
            },
            "agents": [{"tool_calls": 3, "tool_failures": 0}],
            "grounding": {
                "evidence": 2,
                "evidence_tool_called": 2,
                "numbers": 4,
                "numbers_grounded": 4 - len(ungrounded),
                "ungrounded": ungrounded,
            },
            "rca_grounding": {"numbers": 0, "numbers_grounded": 0, "ungrounded": []},
        }

    text = render([row("qwen3:8b", True, []), row("llama3.1:8b", False, ["7.5 in: p99"])])
    assert "| | qwen3:8b | llama3.1:8b |" in text
    assert "| Fully correct | 1/1 (100%) | 0/1 (0%) |" in text
    assert "wrong category" in text
    assert "llama3.1:8b: 7.5 in: p99" in text
    json.dumps(text)


def test_report_without_any_investigation_explains_why():
    text = render([{"incident": "inc-003", "model": None, "error": "none of ['HighMemory'] fired"}])
    assert "No investigation ran" in text
    assert "HighMemory" in text
