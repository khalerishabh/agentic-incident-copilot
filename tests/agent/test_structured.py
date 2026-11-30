import pytest
from langchain_core.messages import HumanMessage
from pydantic import BaseModel, Field

from copilot.agent.structured import StructuredOutputError, structured_output
from copilot.config import LLMConfig
from copilot.llm import OllamaFactory

from .scripted import ScriptedFactory, answer


class Finding(BaseModel):
    service: str
    confidence: float = Field(ge=0, le=1)


async def test_valid_reply_on_first_try_with_schema_sent_to_ollama():
    factory = ScriptedFactory(answer('{"service": "payments", "confidence": 0.8}', tokens=70))
    result = await structured_output(factory, Finding, [HumanMessage("evidence")], "Summarise.")
    assert result.value == Finding(service="payments", confidence=0.8)
    assert result.attempts == 1 and result.tokens == 70
    assert factory.calls[0]["json_schema"]["title"] == "Finding"
    assert factory.calls[0]["think"] is False


async def test_invalid_reply_is_corrected_with_the_validation_error():
    factory = ScriptedFactory(
        answer('{"service": "payments", "confidence": 3}'),
        answer('{"service": "payments", "confidence": 0.6}'),
    )
    result = await structured_output(factory, Finding, [], "Summarise.", retries=1)
    assert result.attempts == 2
    feedback = factory.model.seen[1][-1].content
    assert "did not validate" in feedback and "confidence" in feedback


async def test_code_fences_and_prose_around_json_are_tolerated():
    factory = ScriptedFactory(
        answer('Here you go:\n```json\n{"service": "orders", "confidence": 0.5}\n```')
    )
    result = await structured_output(factory, Finding, [], "Summarise.")
    assert result.value.service == "orders"


async def test_gives_up_with_a_clear_error():
    factory = ScriptedFactory(answer("not json"), answer('{"service": 1}'))
    with pytest.raises(StructuredOutputError, match="no valid Finding after 2 attempts"):
        await structured_output(factory, Finding, [], "Summarise.", retries=1)


def test_ollama_factory_applies_gpu_friendly_settings():
    cfg = LLMConfig(model="qwen3:8b", num_ctx=8192)
    llm = OllamaFactory(cfg).chat(think=True, json_schema={"type": "object"})
    assert llm.num_ctx == 8192
    assert llm.reasoning is True
    assert llm.format == {"type": "object"}
    assert llm.temperature == 0.0
