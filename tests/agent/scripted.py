from collections.abc import Callable, Sequence
from typing import Any

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import AIMessage, BaseMessage
from langchain_core.outputs import ChatGeneration, ChatResult
from pydantic import Field

Step = AIMessage | Exception | Callable[[list[BaseMessage]], AIMessage]


def usage(total: int) -> dict[str, int]:
    return {"input_tokens": total - 10, "output_tokens": 10, "total_tokens": total}


def call(name: str, call_id: str = "c1", tokens: int = 100, **args: Any) -> AIMessage:
    return AIMessage(
        content="",
        tool_calls=[{"name": name, "args": args, "id": call_id, "type": "tool_call"}],
        usage_metadata=usage(tokens),
    )


def answer(text: str, tokens: int = 50) -> AIMessage:
    return AIMessage(content=text, usage_metadata=usage(tokens))


class ScriptedChatModel(BaseChatModel):
    """Replays a fixed script of replies, recording what it was sent. Stands in for Ollama."""

    script: list[Any] = Field(default_factory=list)
    seen: list[list[BaseMessage]] = Field(default_factory=list)
    bound_tool_names: list[str] = Field(default_factory=list)

    @property
    def _llm_type(self) -> str:
        return "scripted"

    def _generate(
        self, messages: list[BaseMessage], stop: Any = None, run_manager: Any = None, **kwargs: Any
    ) -> ChatResult:
        self.seen.append(list(messages))
        if not self.script:
            raise AssertionError("scripted model ran out of replies")
        step = self.script.pop(0)
        if isinstance(step, Exception):
            raise step
        message = step(messages) if callable(step) else step
        return ChatResult(generations=[ChatGeneration(message=message)])

    def bind_tools(self, tools: Sequence[Any], **kwargs: Any) -> "ScriptedChatModel":
        self.bound_tool_names = [t.name for t in tools]
        return self


class ScriptedFactory:
    model_name = "scripted"

    def __init__(self, *script: Step) -> None:
        self.model = ScriptedChatModel(script=list(script))
        self.calls: list[dict[str, Any]] = []

    def chat(self, *, think: bool = False, json_schema: dict[str, Any] | None = None):
        self.calls.append({"think": think, "json_schema": json_schema})
        return self.model
