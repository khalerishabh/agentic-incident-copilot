import json
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Generic, TypeVar

from langchain_core.messages import AIMessage, BaseMessage, HumanMessage
from pydantic import BaseModel, ValidationError

from .. import tracing
from ..llm import LLMFactory, ainvoke
from .loop import tokens_used

T = TypeVar("T", bound=BaseModel)


class StructuredOutputError(Exception):
    pass


@dataclass
class Structured(Generic[T]):
    value: T
    tokens: int
    attempts: int


def _json_text(content: object) -> str:
    """Pull the JSON object out of a reply, tolerating code fences or stray prose."""
    text = str(content).strip()
    if text.startswith("```"):
        text = text.strip("`")
        text = text[text.find("{") :] if "{" in text else text
    start, end = text.find("{"), text.rfind("}")
    return text[start : end + 1] if start != -1 and end > start else text


async def structured_output(
    factory: LLMFactory,
    schema: type[T],
    messages: Sequence[BaseMessage],
    instruction: str,
    *,
    retries: int = 1,
    think: bool = False,
) -> Structured[T]:
    """Ask for a reply that validates against `schema`. Ollama enforces the JSON schema while
    decoding; validation still runs, and a failure is sent back once with the exact error."""
    json_schema = schema.model_json_schema()
    llm = factory.chat(think=think, json_schema=json_schema)
    convo: list[BaseMessage] = [
        *messages,
        HumanMessage(
            f"{instruction}\n\nReply with one JSON object only, matching this schema:\n"
            f"{json.dumps(json_schema)}"
        ),
    ]
    tokens = 0
    last_error = ""
    for attempt in range(1, retries + 2):
        with tracing.span(
            f"structured {schema.__name__}", "LLM", {"structured.attempt": attempt}
        ) as span:
            reply = await ainvoke(llm, convo)
            tracing.record_llm_call(span, tracing.model_name(llm), convo, reply)
            tokens += tokens_used(reply)
            try:
                return Structured(
                    schema.model_validate_json(_json_text(reply.content)), tokens, attempt
                )
            except ValidationError as exc:
                last_error = exc.errors(include_url=False).__repr__()[:1500]
                tracing.fail(span, f"invalid {schema.__name__}: {last_error[:300]}")
        convo += [
            reply if isinstance(reply, AIMessage) else AIMessage(content=str(reply.content)),
            HumanMessage(f"That JSON did not validate: {last_error}\nReturn corrected JSON only."),
        ]
    raise StructuredOutputError(
        f"no valid {schema.__name__} after {retries + 1} attempts: {last_error}"
    )
