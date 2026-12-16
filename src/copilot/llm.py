import asyncio
from collections.abc import Sequence
from typing import Any, Protocol

from langchain_core.language_models.chat_models import BaseChatModel
from langchain_core.messages import BaseMessage
from langchain_core.runnables import Runnable
from langchain_ollama import ChatOllama

from .config import LLMConfig, settings


class LLMFactory(Protocol):
    """Builds chat models for the agents. Tests swap in a scripted model through this seam."""

    model_name: str

    def chat(
        self, *, think: bool = False, json_schema: dict[str, Any] | None = None
    ) -> BaseChatModel: ...


class OllamaFactory:
    def __init__(self, cfg: LLMConfig) -> None:
        self.cfg = cfg
        self.model_name = cfg.model

    def chat(
        self, *, think: bool = False, json_schema: dict[str, Any] | None = None
    ) -> BaseChatModel:
        """json_schema turns on Ollama's constrained decoding: the model cannot emit tokens
        that would break the schema, which matters a lot for small models."""
        return ChatOllama(
            model=self.cfg.model,
            base_url=self.cfg.base_url,
            temperature=self.cfg.temperature,
            num_ctx=self.cfg.num_ctx,
            reasoning=think,
            keep_alive=self.cfg.keep_alive,
            format=json_schema,
            client_kwargs={"timeout": self.cfg.request_timeout_seconds},
        )


def default_factory() -> LLMFactory:
    return OllamaFactory(settings.llm)


RETRY_DELAY_SECONDS = 2.0


def is_transient(exc: BaseException) -> bool:
    """Ollama answers 5xx for passing GPU trouble (a CUDA launch failure while switching
    models, a runner restarting). A second try usually works; anything else is final."""
    status = getattr(exc, "status_code", None)
    return isinstance(status, int) and status >= 500


async def ainvoke(model: Runnable, messages: Sequence[BaseMessage], retries: int = 1) -> Any:
    """Call the model, retrying a transient server error once after a short pause."""
    for attempt in range(retries + 1):
        try:
            return await model.ainvoke(list(messages))
        except Exception as exc:
            if attempt >= retries or not is_transient(exc):
                raise
            await asyncio.sleep(RETRY_DELAY_SECONDS * (attempt + 1))
    raise AssertionError("unreachable")
