"""LLM provider abstraction layer."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from app.config import settings


@dataclass
class LLMResponse:
    """Response from an LLM provider."""

    content: str
    model: str
    usage: dict[str, int]  # {"input_tokens": ..., "output_tokens": ...}


class LLMProvider(ABC):
    """Abstract base for LLM providers."""

    @abstractmethod
    async def complete(
        self,
        system_prompt: str,
        user_message: str,
        max_tokens: int = 2048,
        temperature: float = 0.3,
    ) -> LLMResponse:
        """Send a completion request."""

    @abstractmethod
    async def analyze(
        self,
        system_prompt: str,
        data: dict[str, object],
        question: str,
        max_tokens: int = 2048,
    ) -> LLMResponse:
        """Analyze structured data with a question."""


def get_provider() -> LLMProvider:
    """Factory: returns the configured LLM provider."""
    if settings.llm_provider == "openai":
        from app.llm.openai import OpenAIProvider

        return OpenAIProvider()
    else:
        from app.llm.anthropic import AnthropicProvider

        return AnthropicProvider()
