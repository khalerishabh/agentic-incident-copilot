import operator
from typing import Annotated, Literal, TypedDict

from pydantic import BaseModel, Field

AgentName = Literal["metrics", "logs", "code"]
FixAction = Literal["rollback", "restart", "scale", "disable_flag", "none"]
FaultCategory = Literal[
    "latency",
    "error_rate",
    "memory_leak",
    "cpu_saturation",
    "db_pool_exhaustion",
    "slow_query",
    "bad_config",
    "bad_deploy",
    "dependency_timeout",
    "unknown",
]


class Alert(BaseModel):
    name: str
    service: str
    severity: str = "page"
    summary: str = ""
    labels: dict[str, str] = Field(default_factory=dict)
    starts_at: str = ""


class EvidenceItem(BaseModel):
    tool: str = Field(description="Name of the tool whose result showed this")
    observation: str = Field(description="What that tool result showed, including the numbers")


class AgentReport(BaseModel):
    """What one investigator concluded, plus how the run went, for the RCA writer and for
    the people reviewing the incident."""

    agent: AgentName
    status: Literal["ok", "failed", "skipped"]
    evidence_found: bool = False
    summary: str = ""
    suspected_service: str | None = None
    evidence: list[EvidenceItem] = Field(default_factory=list)
    confidence: float = 0.0
    stopped: str = ""
    steps: int = 0
    tool_calls: int = 0
    tool_failures: int = 0
    tokens: int = 0
    seconds: float = 0.0
    error: str | None = None


class RunbookHit(BaseModel):
    runbook: str
    section: str
    content: str


class RootCause(BaseModel):
    service: str | None
    category: FaultCategory
    culprit_commit: str | None = None
    explanation: str
    confidence: float = Field(ge=0.0, le=1.0)


class ProposedFix(BaseModel):
    action: FixAction
    target: str
    params: dict = Field(default_factory=dict)
    rationale: str = ""


class IncidentState(TypedDict, total=False):
    incident_id: str
    alert: Alert
    plan: list[AgentName]
    reports: Annotated[list[AgentReport], operator.add]
    runbook_hits: list[RunbookHit]
    tokens_used: Annotated[int, operator.add]
    root_cause: RootCause | None
    proposed_fix: ProposedFix | None
    guardrail_violations: list[str]
    approval: Literal["pending", "approved", "rejected", "blocked"]
    reviewer_note: str
    execution_result: str
