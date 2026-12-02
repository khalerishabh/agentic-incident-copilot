from langchain_core.messages import HumanMessage
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.types import Command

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
    graph = build_graph(checkpointer=InMemorySaver(), deps=deps(factory, **kw))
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
