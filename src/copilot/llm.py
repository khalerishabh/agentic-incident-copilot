from typing import Any, Protocol

from langchain_core.language_models.chat_models import BaseChatModel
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
