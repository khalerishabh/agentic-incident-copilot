from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer

from .state import AgentReport, Alert, EvidenceItem, ProposedFix, RootCause, RunbookHit

STATE_TYPES = (Alert, AgentReport, EvidenceItem, RunbookHit, RootCause, ProposedFix)


def serializer() -> JsonPlusSerializer:
    """Checkpoints store incident state between steps, including while an incident waits for
    approval. LangGraph only loads classes it was told are safe, so register ours."""
    return JsonPlusSerializer(
        allowed_msgpack_modules=[(t.__module__, t.__name__) for t in STATE_TYPES]
    )
