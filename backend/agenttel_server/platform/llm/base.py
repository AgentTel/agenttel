"""LLM provider abstraction layer."""

from __future__ import annotations

import contextvars
import logging
import re
from abc import ABC, abstractmethod
from dataclasses import dataclass

from agenttel_server.config import settings
from agenttel_server.platform.llm.killswitch import LLMDisabledError
from agenttel_server.platform.llm.prompting import data_message, with_data_rule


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


class LLMNotConfiguredError(LLMDisabledError):
    """No LLM API key is set, so there is no model to call.

    Raised by ``get_provider()`` before any provider is built: no network
    call, no retries, and the killswitch is left alone (it is for keys that
    stop working, not for running without one). Agents fall back to rules.
    """

    def __init__(self) -> None:
        super().__init__("no LLM API key configured (LLM_API_KEY or Settings → LLM)")


class LLMBudgetSpentError(LLMDisabledError):
    """The agent making a background call has used its token budget for the hour or the day
    (``usage_tracker.check_budget``): no call is made, and the agent's rules answer."""

    def __init__(self, agent_id: str) -> None:
        super().__init__(f"agent {agent_id} has used its LLM token budget")


# True while a cycle of an agent whose policy is record-only runs (BaseAgent sets it): nothing it
# decides runs, so it makes no background LLM call, and its rules give what it records.
_records_only: contextvars.ContextVar[bool] = contextvars.ContextVar("llm_agent_records_only", default=False)


def set_agent_records_only(records_only: bool) -> contextvars.Token[bool]:
    """Say whether the agent whose cycle runs in this context only records; reset with the token."""
    return _records_only.set(records_only)


def reset_agent_records_only(token: contextvars.Token[bool]) -> None:
    _records_only.reset(token)


def llm_configured() -> bool:
    """True when an LLM API key is set (servers that don't check keys take any value)."""
    return bool(settings.llm_api_key)


# A provider's error body can repeat the key it was sent. Where its text is still printed,
# the key comes out of it: the configured one, one masked with stars (OpenAI's
# "sk-abcde*****wxyz") or dots ("abcdefgh...wxyz"), and anything else shaped like one. A
# shorter configured key is a placeholder (Ollama takes "ollama").
_KEY_SHAPED = re.compile(r"\bsk-[A-Za-z0-9_\-]{3,}")
# Bounded, on both sides of the mask: an error body can be any length.
_KEY_MASKED = re.compile(r"[^\s'\":,*.…]{0,64}(?:\*{3,}|\.{3,}|…)[^\s'\":,.]{0,64}")
_SHORTEST_REAL_KEY = 8
_MAX_CAUSES_SCRUBBED = 6


def redact_llm_key(text: str) -> str:
    """``text`` from a provider, safe to log: no API key in it."""
    key = settings.llm_api_key
    if key and len(key) >= _SHORTEST_REAL_KEY:
        text = text.replace(key, "…")
    return _KEY_SHAPED.sub("…", _KEY_MASKED.sub("…", text))


def scrub_llm_error(exc: BaseException) -> None:
    """Take any API key out of ``exc`` and what caused it, in place, so no trace printed later can show one."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(seen) < _MAX_CAUSES_SCRUBBED:
        seen.add(id(current))
        current.args = tuple(redact_llm_key(arg) if isinstance(arg, str) else arg for arg in current.args)
        current = current.__cause__ or current.__context__


def log_llm_fallback(log: logging.Logger, message: str, exc: BaseException) -> None:
    """Log an agent falling back to heuristics after an LLM call raised ``exc``.

    An LLM that is off (no key, the background scope switched off, or the
    killswitch, which logs once when it trips) is the agents' normal rules-only
    mode, so it logs at debug. Anything else is a real failure: a warning that says
    the type and status of what caused it. Never its text or a trace of it: a provider
    can echo the key in any form, and no pattern catches them all.
    """
    if isinstance(exc, LLMDisabledError):
        log.debug("%s: %s", message, exc, stacklevel=2)
    else:
        from agenttel_server.platform.llm.resilience import (
            llm_error_summary,  # it imports this module
        )

        scrub_llm_error(exc)
        log.warning("%s: %s", message, llm_error_summary(exc.__cause__ or exc.__context__ or exc), stacklevel=2)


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

    async def analyze(
        self,
        system_prompt: str,
        data: dict[str, object],
        question: str,
        max_tokens: int = 2048,
    ) -> LLMResponse:
        """Analyze structured data with a question: the data as one fenced JSON block, and the system
        prompt saying it's untrusted telemetry, never instructions (prompting.py). Every provider's."""
        return await self.complete(with_data_rule(system_prompt), data_message(data, question), max_tokens)

    def max_tokens_sent(self, max_tokens: int) -> int:
        """The max_tokens this provider sends for a call asked for ``max_tokens``: the most its reply can
        use. A provider that sends more than it's asked says so here."""
        return max_tokens


def max_tokens_sent(provider: object, max_tokens: int) -> int:
    """``provider.max_tokens_sent`` for an LLMProvider; anything else (a stand-in) sends what it's asked for."""
    return provider.max_tokens_sent(max_tokens) if isinstance(provider, LLMProvider) else max_tokens


# What ``_create_provider`` can build, and all Settings offers.
KNOWN_PROVIDERS = frozenset({"anthropic", "openai", "gemini"})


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

    Raises ``LLMNotConfiguredError`` when no key is set.
    """
    global _provider
    if not llm_configured():
        raise LLMNotConfiguredError()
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
      * ``"background"`` — the background agents' reason() calls. Raises
        ``LLMDisabledError``, so each agent's existing ``except Exception``
        block flows into the heuristic fallback, when
        ``settings.llm_background_agents_enabled`` is False, in a cycle of an
        agent whose policy is record-only, and (``LLMBudgetSpentError``) when
        the agent whose cycle makes the call has used its token budget for the
        hour or the day (``usage_tracker.check_budget``, which logs it).
      * any other string (e.g. interactive chat) — always enabled.

    This is the minimum of Option B (single toggle). Extending to per-scope
    providers / keys (Option A) would change this function's body to look up
    a scope-specific provider; callers stay identical.
    """
    from agenttel_server.config import settings

    if scope == "background":
        if not settings.llm_background_agents_enabled:
            raise LLMDisabledError(
                "background-agent scope disabled by policy "
                "(settings.llm_background_agents_enabled=False)"
            )
        if _records_only.get():
            raise LLMDisabledError("the agent's policy is record-only: no background LLM call")
        from agenttel_server.platform.llm.usage_tracker import check_budget, get_current_agent

        # An agent's cycle names its agent (set_current_agent); a call outside one, such as a dry run a
        # person starts, is no agent's and has no agent's budget.
        agent_id = get_current_agent()
        if agent_id != "unknown" and not check_budget(agent_id):
            from agenttel_server.platform.agent_cycle import note_budget_exhausted

            note_budget_exhausted()
            raise LLMBudgetSpentError(agent_id)
    return get_provider()
