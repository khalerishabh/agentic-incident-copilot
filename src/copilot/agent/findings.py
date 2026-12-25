from typing import Any, Literal

from pydantic import BaseModel, Field, create_model, model_validator

from ..state import EvidenceItem, FaultCategory, FixAction

CONFIDENCE_GUIDE = (
    "0.0-0.3: no tool result showed abnormal values. "
    "0.3-0.6: abnormal values, but they may be a symptom of another service. "
    "0.6-0.8: one source clearly points at the service. "
    "0.8-1.0: several independent tool results agree."
)


CATEGORY_GUIDE = (
    "Pick by what the evidence shows: "
    "error_rate = the service itself returns errors (such as 5xx or internal errors); "
    "latency = requests are slow but mostly succeed; "
    "dependency_timeout = calls to a dependency time out (timeouts, not error responses); "
    "memory_leak = memory grows steadily; "
    "cpu_saturation = CPU near its limit (cpu_busy), even when errors or slowness are "
    "what callers see; "
    "db_pool_exhaustion = waiting for database connections or pool timeouts; "
    "slow_query = database queries are slow; "
    "bad_config = a configuration change caused it; "
    "bad_deploy = a release or commit caused it; "
    "unknown = the evidence does not say."
)


def _service_type(services: list[str]) -> Any:
    """A Literal of the configured services: Ollama's constrained decoding then cannot
    produce a service name that does not exist."""
    return Literal[tuple(services)] if services else str  # type: ignore[valid-type]


class _FindingRules(BaseModel):
    evidence_found: bool
    suspected_service: Any = None
    evidence: list[EvidenceItem] = Field(default_factory=list)
    confidence: float = 0.0

    @model_validator(mode="after")
    def _consistent(self) -> "_FindingRules":
        if not self.evidence_found:
            if self.suspected_service is not None:
                raise ValueError("suspected_service must be null when evidence_found is false")
            if self.confidence > 0.3:
                raise ValueError("confidence must be at most 0.3 when evidence_found is false")
        elif not self.evidence:
            raise ValueError("evidence_found is true, so list the evidence items")
        elif self.suspected_service is None and self.confidence > 0.5:
            raise ValueError(
                "the evidence points at a service, so set suspected_service to the service "
                "where the problem starts; if it points at none, confidence must be at most 0.5"
            )
        return self


def _evidence_type(tools: list[str] | None) -> Any:
    """Evidence may only cite tools the agent really called: small models otherwise cite
    the agent ("metrics") or a tool they never ran."""
    if not tools:
        return EvidenceItem
    tool_type: Any = Literal[tuple(tools)]
    return create_model(
        "Evidence",
        tool=(tool_type, Field(description="Name of the tool whose result showed this")),
        observation=(
            str,
            Field(description="What that tool result showed, including the numbers"),
        ),
    )


def finding_model(services: list[str], tools: list[str] | None = None) -> type[BaseModel]:
    evidence_type: Any = list[_evidence_type(tools)]  # type: ignore[misc]
    return create_model(
        "Finding",
        __base__=_FindingRules,
        evidence_found=(
            bool,
            Field(description="True only if a tool result showed abnormal values"),
        ),
        summary=(str, Field(description="What the evidence shows, in two or three sentences")),
        suspected_service=(
            _service_type(services) | None,
            Field(default=None, description="Where the problem starts; null if no evidence"),
        ),
        evidence=(
            evidence_type,
            Field(default_factory=list, max_length=6, description="One item per tool result"),
        ),
        confidence=(float, Field(ge=0, le=1, description=CONFIDENCE_GUIDE)),
    )


class _DraftRules(BaseModel):
    evidence_found: bool
    service: Any = None
    fix_action: FixAction = "none"
    fix_target: Any = None
    fix_to_sha: str | None = None
    fix_replicas: int | None = None
    confidence: float = 0.0

    @model_validator(mode="after")
    def _consistent(self) -> "_DraftRules":
        if not self.evidence_found and self.fix_action != "none":
            raise ValueError("without evidence the fix_action must be none")
        if self.evidence_found and self.confidence >= 0.6 and self.fix_action == "none":
            raise ValueError(
                "the evidence is strong (confidence >= 0.6), so propose a fix from the default "
                "fixes for this category; a human approves it before anything runs. Use none "
                "only if the evidence is weak, and then lower the confidence"
            )
        if self.fix_action != "none" and self.fix_target is None:
            raise ValueError("fix_target is required unless fix_action is none")
        if self.fix_action == "rollback" and not self.fix_to_sha:
            raise ValueError("rollback needs fix_to_sha, the commit to roll back to")
        if self.fix_action == "scale" and not self.fix_replicas:
            raise ValueError("scale needs fix_replicas")
        return self


def rca_draft_model(services: list[str], saturated: set[str] | None = None) -> type[BaseModel]:
    """Flat fields on purpose: small models fill flat JSON far more reliably than nested.

    `saturated` are services measured at their CPU limit. Blaming one of them for errors or
    latency is sent back: in the eval, qwen3:8b called a CPU-saturated service "latency" even
    with cpu_busy in front of it, because slowness is what every caller reported."""
    service = _service_type(services)
    model = create_model(
        "RootCauseDraft",
        __base__=_DraftRules,
        evidence_found=(bool, Field(description="True if the reports contain real evidence")),
        service=(service | None, Field(default=None, description="Service where it starts")),
        category=(FaultCategory, Field(description=CATEGORY_GUIDE)),
        culprit_commit=(
            str | None,
            Field(default=None, description="Commit sha shown to cause it, else null"),
        ),
        explanation=(
            str,
            Field(description="Root cause in three to five sentences, citing evidence"),
        ),
        confidence=(float, Field(ge=0, le=1, description=CONFIDENCE_GUIDE)),
        fix_action=(FixAction, Field(description="'none' when unsure; prefer runbook guidance")),
        fix_target=(service | None, Field(default=None, description="Service the fix acts on")),
        fix_to_sha=(str | None, Field(default=None, description="Only for rollback")),
        fix_replicas=(int | None, Field(default=None, description="Only for scale, 1-5")),
        fix_rationale=(str, Field(description="Why this fix, in one or two sentences")),
    )
    if not saturated:
        return model
    busy = frozenset(saturated)

    def _saturation(self: Any) -> Any:
        if self.service in busy and self.category != "cpu_saturation":
            raise ValueError(
                f"{self.service} is at its CPU limit (cpu_busy in compare_services): its errors "
                "or slowness are the result, so the category is cpu_saturation"
            )
        return self

    validator: Any = model_validator(mode="after")(_saturation)
    return create_model("RootCauseDraft", __base__=model, __validators__={"_saturation": validator})
