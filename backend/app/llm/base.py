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
    latency_ms: float = 0.0  # time taken for this call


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


def _create_provider(name: str) -> LLMProvider | None:
    """Create a raw LLM provider by name."""
    if name == "openai":
        from app.llm.openai import OpenAIProvider

        return OpenAIProvider()
    elif name == "anthropic":
        from app.llm.anthropic import AnthropicProvider

        return AnthropicProvider()
    return None


_provider: LLMProvider | None = None


def get_provider() -> LLMProvider:
    """Returns a shared resilient LLM provider (singleton).

    All agents share one provider instance so they reuse the same HTTP client,
    circuit breaker state, and retry logic.  Configured via LLM_API_KEY,
    LLM_PROVIDER, and LLM_FALLBACK_PROVIDER env vars / settings.
    """
    global _provider
    if _provider is not None:
        return _provider

    from app.llm.resilience import ResilienceConfig, ResilientLLMProvider

    primary = _create_provider(settings.llm_provider)
    if primary is None:
        raise ValueError(f"Unknown LLM provider: {settings.llm_provider}")

    fallback = (
        _create_provider(settings.llm_fallback_provider)
        if settings.llm_fallback_provider
        else None
    )

    config = ResilienceConfig(
        max_retries=settings.llm_retry_max_attempts,
        base_delay=settings.llm_retry_base_delay,
        max_delay=settings.llm_retry_max_delay,
        timeout_seconds=settings.llm_timeout_seconds,
        circuit_breaker_threshold=settings.llm_circuit_breaker_threshold,
        circuit_breaker_reset_seconds=settings.llm_circuit_breaker_reset_seconds,
    )

    _provider = ResilientLLMProvider(primary, fallback, config)
    return _provider


def reset_provider() -> None:
    """Clear the cached provider so the next get_provider() picks up new settings."""
    global _provider
    _provider = None
