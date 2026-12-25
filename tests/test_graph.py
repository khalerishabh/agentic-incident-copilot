from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

from copilot.checkpointing import serializer
from copilot.graph import build_graph
from copilot.nodes.investigators import agent_budget, build_task
from copilot.state import AgentReport, Alert

from .agent.fake_stack import deps, draft, finding, settings
from .agent.scripted import ScriptedFactory, answer, call

ALERT = Alert(name="HighErrorRate", service="gateway", summary="5xx above 5%")


def _tasks(factory: ScriptedFactory) -> list[str]:
    """The task message each investigator was started with."""
    return [
        m[1].content for m in factory.model.seen if len(m) == 2 and isinstance(m[1], HumanMessage)
    ]


async def _start(factory, thread: str, **kw):
    graph = build_graph(checkpointer=InMemorySaver(serde=serializer()), deps=deps(factory, **kw))
    cfg = {"configurable": {"thread_id": thread}}
    await graph.ainvoke({"incident_id": thread, "alert": ALERT}, cfg)
    return graph, cfg


async def test_sequential_investigation_finds_payments_and_waits_for_approval():
    factory = ScriptedFactory(
        call("compare_services", "a", window="5m"),
        call("upstream_errors", "b", window="5m"),
        answer("payments is the likely origin"),
        answer(finding("payments", 0.8, "upstream_errors")),
        call("error_summary", "c", service="payments", since_minutes=15),
        answer("payments logs internal processing errors"),
        answer(finding("payments", 0.85, "error_summary")),
        call("recent_commits", "d", service="payments", since_hours=24),
        answer("no recent commits"),
        answer(finding(None, 0.1)),
        answer(draft("restart", "payments")),
    )
    graph, cfg = await _start(factory, "t1")
    snap = await graph.aget_state(cfg)
    assert snap.next == ("approval",)

    reports = {r.agent: r for r in snap.values["reports"]}
    assert [r.agent for r in snap.values["reports"]] == ["metrics", "logs", "code"]
    assert reports["metrics"].suspected_service == "payments"
    assert reports["code"].evidence_found is False and reports["code"].suspected_service is None
    assert snap.values["root_cause"].service == "payments"
    assert snap.values["proposed_fix"].target == "payments"
    assert snap.values["runbook_hits"][0].runbook == "high-error-rate"
    assert snap.values["tokens_used"] > 0

    tasks = _tasks(factory)
    assert "Find which service the problem starts in" in tasks[0]
    assert "Metrics point at payments" in tasks[1]
    assert "code change to payments" in tasks[2]

    result = await graph.ainvoke(Command(resume={"approved": True}), cfg)
    assert result["approval"] == "approved"
    assert result["execution_result"].startswith("DRY RUN: would restart payments")


async def test_a_failed_agent_does_not_stop_the_incident():
    factory = ScriptedFactory(
        ConnectionError("ollama is not running"),
        call("error_summary", "c", service="gateway", since_minutes=15),
        call("error_summary", "d", service="payments", since_minutes=15),
        answer("payments is where it starts"),
        answer(finding("payments", 0.7, "error_summary")),
        call("recent_commits", "e", service="payments", since_hours=24),
        answer("nothing"),
        answer(finding(None, 0.1)),
        answer(draft("restart", "payments")),
    )
    graph, cfg = await _start(factory, "t2")
    snap = await graph.aget_state(cfg)
    reports = {r.agent: r for r in snap.values["reports"]}
    assert reports["metrics"].status == "failed"
    assert "ollama is not running" in reports["metrics"].error
    assert reports["logs"].suspected_service == "payments"
    assert snap.next == ("approval",)
    assert "Start from gateway" in _tasks(factory)[1]


async def test_no_evidence_means_no_fix_and_no_approval_request():
    factory = ScriptedFactory(
        call("compare_services", "a", window="5m"),
        answer("all services healthy"),
        answer(finding(None, 0.1)),
        call("error_summary", "b", service="gateway", since_minutes=15),
        answer("no errors"),
        answer(finding(None, 0.1)),
        call("recent_commits", "c", service="gateway", since_hours=24),
        answer("nothing"),
        answer(finding(None, 0.05)),
        answer(draft("none", None)),
    )
    graph, cfg = await _start(factory, "t3", failing=False)
    snap = await graph.aget_state(cfg)
    assert snap.next == ()
    assert snap.values["approval"] == "rejected"
    assert snap.values["proposed_fix"].action == "none"


async def test_finding_that_blames_without_evidence_is_sent_back_and_corrected():
    blame_anyway = finding(None, 0.1).replace(
        '"suspected_service": null', '"suspected_service": "gateway"'
    )
    factory = ScriptedFactory(
        call("compare_services", "a", window="5m"),
        answer("nothing wrong"),
        answer(blame_anyway),
        answer(finding(None, 0.1)),
    )
    graph, cfg = await _start(factory, "t4", failing=False, agents_enabled=["metrics"])
    snap = await graph.aget_state(cfg)
    metrics = snap.values["reports"][0]
    assert metrics.status == "ok" and metrics.suspected_service is None
    correction = factory.model.seen[3][-1].content
    assert "suspected_service must be null when evidence_found is false" in correction


async def test_strong_finding_must_name_the_service_it_points_at():
    no_suspect = finding("payments", 0.8, "compare_services").replace(
        '"suspected_service": "payments"', '"suspected_service": null'
    )
    factory = ScriptedFactory(
        call("compare_services", "a", window="5m"),
        answer("payments is failing"),
        answer(no_suspect),
        answer(finding("payments", 0.8, "compare_services")),
    )
    graph, cfg = await _start(factory, "t6", agents_enabled=["metrics"])
    metrics = (await graph.aget_state(cfg)).values["reports"][0]
    assert metrics.suspected_service == "payments"
    assert "set suspected_service" in factory.model.seen[3][-1].content


def test_a_report_without_a_suspect_is_never_the_lead():
    from copilot.nodes.investigators import leading_suspect

    vague = AgentReport(
        agent="logs", status="ok", evidence_found=True, suspected_service=None, confidence=0.9
    )
    named = AgentReport(
        agent="metrics",
        status="ok",
        evidence_found=True,
        suspected_service="payments",
        confidence=0.7,
    )
    assert leading_suspect([vague, named]) is named
    assert leading_suspect([vague]) is None


async def test_evidence_can_only_cite_tools_the_agent_called():
    cites_agent = finding("payments", 0.8, "metrics")
    factory = ScriptedFactory(
        call("compare_services", "a", window="5m"),
        answer("payments is failing"),
        answer(cites_agent),
        answer(finding("payments", 0.8, "compare_services")),
    )
    graph, cfg = await _start(factory, "t7", agents_enabled=["metrics"])
    report = (await graph.aget_state(cfg)).values["reports"][0]
    assert [e.tool for e in report.evidence] == ["compare_services"]
    schema = next(c["json_schema"] for c in factory.calls if c["json_schema"])
    assert schema["title"] == "Finding"
    assert "compare_services" in str(schema) and "upstream_errors" not in str(schema)


async def test_rca_on_a_cpu_saturated_service_is_corrected_to_cpu_saturation():
    """Regression from the eval: qwen3:8b called a CPU-saturated payments "latency"."""
    slow = draft("scale", "payments").replace('"error_rate"', '"latency"')
    slow = slow.replace('"fix_replicas": null', '"fix_replicas": 2')
    saturated = slow.replace('"latency"', '"cpu_saturation"')
    factory = ScriptedFactory(
        call("compare_services", "a", window="5m"),
        answer("payments is slow"),
        answer(finding("payments", 0.8, "compare_services")),
        answer(slow),
        answer(saturated),
    )
    graph, cfg = await _start(factory, "t8", agents_enabled=["metrics"], cpu_busy="payments")
    values = (await graph.aget_state(cfg)).values
    assert values["root_cause"].category == "cpu_saturation"
    sent = factory.model.seen[-1]
    assert "services at their CPU limit: payments (1.0 cores)" in sent[1].content
    assert "the category is cpu_saturation" in sent[-1].content


async def test_answering_without_tools_is_not_accepted_as_a_finding():
    factory = ScriptedFactory(answer("probably the database"))
    graph, cfg = await _start(factory, "t5", agents_enabled=["metrics"])
    report = (await graph.aget_state(cfg)).values["reports"][0]
    assert report.status == "failed"
    assert "without calling any tool" in report.error


def test_code_agent_is_skipped_when_no_repos_are_configured():
    from copilot.nodes.investigators import Deps
    from copilot.nodes.supervisor import make_supervisor

    s = settings()
    for svc in s.services:
        svc.repo = None
    plan = make_supervisor(Deps(settings=s, factory=None, load_tools=None))({})["plan"]  # type: ignore[arg-type]
    assert plan == ["metrics", "logs"]


def test_later_agents_get_a_fair_share_of_what_is_left():
    s = settings(budget={"tokens_per_incident": 60_000})
    assert agent_budget(s, used=0, agents_left=3) == (60_000 - 6_000) // 3
    assert agent_budget(s, used=59_000, agents_left=1) == 3_000


def test_logs_task_falls_back_to_the_alert_service_without_a_lead():
    nothing = AgentReport(agent="metrics", status="ok", evidence_found=False, summary="healthy")
    task = build_task("logs", ALERT, [nothing])
    assert "Start from gateway" in task
    assert "metrics: found nothing abnormal" in task


def test_tasks_pin_the_time_window():
    assert "since_minutes=20" in build_task("logs", ALERT, [], lookback=20)
    assert "minutes=20 for red_timeline" in build_task("metrics", ALERT, [], lookback=20)


def _sample_state() -> dict:
    from copilot.state import EvidenceItem, ProposedFix, RootCause, RunbookHit

    report = AgentReport(
        agent="metrics",
        status="ok",
        evidence_found=True,
        suspected_service="payments",
        evidence=[EvidenceItem(tool="upstream_errors", observation="payments origin")],
        confidence=0.8,
    )
    return {
        "alert": ALERT,
        "reports": [report],
        "runbook_hits": [RunbookHit(runbook="high-error-rate", section="Fix", content="x")],
        "root_cause": RootCause(
            service="payments", category="error_rate", explanation="e", confidence=0.8
        ),
        "proposed_fix": ProposedFix(action="restart", target="payments"),
    }


def test_strict_checkpoint_loading_needs_our_allowlist():
    """LangGraph will soon refuse unregistered classes when loading a checkpoint, and it
    does so silently, returning plain dicts. Pausing for approval and resuming depends on
    every state class surviving the round trip."""
    from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

    state = _sample_state()
    strict = JsonPlusSerializer(allowed_msgpack_modules=None)
    assert not isinstance(strict.loads_typed(strict.dumps_typed(state))["alert"], Alert)

    ours = serializer()
    loaded = ours.loads_typed(ours.dumps_typed(state))
    assert loaded == state
    assert loaded["reports"][0].evidence[0].tool == "upstream_errors"


def test_category_definitions_reach_the_model():
    from copilot.agent.findings import rca_draft_model

    schema = rca_draft_model(["payments"]).model_json_schema()
    description = schema["properties"]["category"]["description"]
    assert "error_rate = the service itself returns errors" in description
    assert "timeouts, not error responses" in description


def test_strong_evidence_with_no_fix_is_sent_back():
    import json

    import pytest
    from pydantic import ValidationError

    from copilot.agent.findings import rca_draft_model

    schema = rca_draft_model(["payments"])
    no_fix = json.loads(draft("restart", "payments"))
    no_fix.update(fix_action="none", fix_target=None, confidence=0.8)
    with pytest.raises(ValidationError, match="propose a fix from the default"):
        schema.model_validate(no_fix)
    no_fix["confidence"] = 0.4
    assert schema.model_validate(no_fix).fix_action == "none"
