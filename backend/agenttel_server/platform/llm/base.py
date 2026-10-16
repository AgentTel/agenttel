"""LLM provider abstraction layer."""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass

from agenttel_server.config import settings


class LLMRefusalError(Exception):
    """The model declined the request (safety classifier), after any fallback.

    This is an answer about one request, not a provider failure: the
    resilience layer does not retry it and it never trips the killswitch.
    Agents catch it like any other LLM error and fall back to heuristics.
    """

    def __init__(self, category: str | None = None, explanation: str | None = None) -> None:
        self.category = category
        self.explanation = explanation
        super().__init__(f"LLM declined the request (category: {category or 'unspecified'})")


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
        json_mode: bool = False,
    ) -> LLMResponse:
        """Send a completion request.

        When json_mode=True, the provider enforces valid JSON output
        (e.g. Gemini response_mime_type, OpenAI response_format).
        """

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
        from agenttel_server.platform.llm.openai import OpenAIProvider

        return OpenAIProvider()
    elif name == "anthropic":
        from agenttel_server.platform.llm.anthropic import AnthropicProvider

        return AnthropicProvider()
    elif name == "gemini":
        from agenttel_server.platform.llm.gemini import GeminiProvider

        return GeminiProvider()
    return None


_provider: LLMProvider | None = None
_provider_generation: int = 0


def get_provider() -> LLMProvider:
    """Returns a shared resilient LLM provider (singleton).

    All agents share one provider instance so they reuse the same HTTP client,
    circuit breaker state, and retry logic.  Configured via LLM_API_KEY,
    LLM_PROVIDER, and LLM_FALLBACK_PROVIDER env vars / settings.
    """
    global _provider
    if _provider is not None:
        return _provider

    from agenttel_server.platform.llm.resilience import ResilienceConfig, ResilientLLMProvider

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

    _provider = ResilientLLMProvider(primary, fallback, config, generation=_provider_generation)
    return _provider


def get_provider_generation() -> int:
    """Return current provider generation (incremented on reset)."""
    return _provider_generation


def reset_provider() -> None:
    """Clear the cached provider so the next get_provider() picks up new settings."""
    global _provider, _provider_generation
    _provider_generation += 1
    _provider = None


def get_provider_for_scope(scope: str) -> LLMProvider:
    """Scope-aware provider getter. Raises ``LLMDisabledError`` when disabled.

    Scopes:
      * ``"background"`` — the background agents' reason() calls. Gated by
        ``settings.llm_background_agents_enabled``. When False, raises
        ``LLMDisabledError`` so each agent's existing ``except Exception``
        block flows into the heuristic fallback.
      * any other string (e.g. interactive chat) — always enabled.

    This is the minimum of Option B (single toggle). Extending to per-scope
    providers / keys (Option A) would change this function's body to look up
    a scope-specific provider; callers stay identical.
    """
    from agenttel_server.config import settings
    from agenttel_server.platform.llm.killswitch import LLMDisabledError

    if scope == "background" and not settings.llm_background_agents_enabled:
        raise LLMDisabledError(
            "background-agent scope disabled by policy "
            "(settings.llm_background_agents_enabled=False)"
        )
    return get_provider()
