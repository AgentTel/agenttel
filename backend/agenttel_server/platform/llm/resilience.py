"""Production-grade resilience layer for LLM providers.

Implements retry with exponential backoff, circuit breaker, timeout,
fallback, cost tracking, and observability metrics.
"""

from __future__ import annotations

import asyncio
import enum
import logging
import random
import time
from dataclasses import dataclass

from agenttel_server.platform.llm.base import LLMProvider, LLMRefusalError, LLMResponse

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ResilienceConfig:
    """Tunable knobs for the resilience wrapper."""

    max_retries: int = 3
    base_delay: float = 1.0  # seconds
    max_delay: float = 10.0  # seconds
    timeout_seconds: float = 120.0
    circuit_breaker_threshold: int = 5  # consecutive failures before OPEN
    circuit_breaker_reset_seconds: float = 60.0  # time in OPEN before HALF_OPEN


# ---------------------------------------------------------------------------
# Circuit Breaker
# ---------------------------------------------------------------------------

class CircuitState(enum.Enum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class CircuitBreakerOpenError(Exception):
    """Raised when the circuit breaker is open and rejects a call."""


class CircuitBreaker:
    """Circuit breaker pattern for LLM calls.

    State machine:
        CLOSED  --[failure_threshold reached]--> OPEN
        OPEN    --[reset_timeout elapsed]------> HALF_OPEN
        HALF_OPEN --[success]-------------------> CLOSED
        HALF_OPEN --[failure]-------------------> OPEN
    """

    def __init__(
        self,
        failure_threshold: int = 5,
        reset_timeout_seconds: float = 60.0,
    ) -> None:
        self._failure_threshold = failure_threshold
        self._reset_timeout = reset_timeout_seconds

        self._state = CircuitState.CLOSED
        self._consecutive_failures: int = 0
        self._last_failure_time: float = 0.0

    # -- Public properties ---------------------------------------------------

    @property
    def state(self) -> CircuitState:
        """Return the *effective* state, transitioning OPEN -> HALF_OPEN if
        the reset timeout has elapsed."""
        if self._state is CircuitState.OPEN:
            elapsed = time.monotonic() - self._last_failure_time
            if elapsed >= self._reset_timeout:
                self._state = CircuitState.HALF_OPEN
        return self._state

    @property
    def consecutive_failures(self) -> int:
        return self._consecutive_failures

    # -- State transitions ---------------------------------------------------

    def before_call(self) -> None:
        """Check whether a call is allowed.  Raises if the circuit is OPEN."""
        current = self.state  # may transition OPEN -> HALF_OPEN
        if current is CircuitState.OPEN:
            raise CircuitBreakerOpenError(
                f"Circuit breaker is OPEN after {self._consecutive_failures} "
                f"consecutive failures"
            )
        # CLOSED and HALF_OPEN both allow the call through.

    def on_success(self) -> None:
        """Record a successful call."""
        if self._state is CircuitState.HALF_OPEN:
            logger.info("Circuit breaker: HALF_OPEN -> CLOSED (success)")
        self._consecutive_failures = 0
        self._state = CircuitState.CLOSED

    def on_failure(self) -> None:
        """Record a failed call."""
        self._consecutive_failures += 1
        self._last_failure_time = time.monotonic()

        if self._state is CircuitState.HALF_OPEN:
            logger.warning("Circuit breaker: HALF_OPEN -> OPEN (failure during probe)")
            self._state = CircuitState.OPEN
        elif self._consecutive_failures >= self._failure_threshold:
            logger.warning(
                "Circuit breaker: CLOSED -> OPEN after %d consecutive failures",
                self._consecutive_failures,
            )
            self._state = CircuitState.OPEN

    def reset(self) -> None:
        """Hard-reset (mainly for tests)."""
        self._state = CircuitState.CLOSED
        self._consecutive_failures = 0
        self._last_failure_time = 0.0


# ---------------------------------------------------------------------------
# Metrics
# ---------------------------------------------------------------------------

@dataclass
class ResilienceMetrics:
    """Observable counters for the resilient provider."""

    total_calls: int = 0
    successful_calls: int = 0
    failed_calls: int = 0
    total_latency_ms: float = 0.0
    circuit_breaker_trips: int = 0
    fallback_calls: int = 0
    refused_calls: int = 0
    total_retries: int = 0
    total_input_tokens: int = 0
    total_output_tokens: int = 0


# ---------------------------------------------------------------------------
# Resilient Provider
# ---------------------------------------------------------------------------

class ResilientLLMProvider(LLMProvider):
    """Production-grade LLM provider with retry, timeout, circuit breaker,
    fallback, cost tracking, and observability metrics.

    Wraps any concrete ``LLMProvider`` and exposes the same interface.
    """

    def __init__(
        self,
        primary: LLMProvider,
        fallback: LLMProvider | None = None,
        config: ResilienceConfig | None = None,
        generation: int = 0,
    ) -> None:
        self._primary = primary
        self._fallback = fallback
        self._config = config or ResilienceConfig()
        self._generation = generation

        self._circuit_breaker = CircuitBreaker(
            failure_threshold=self._config.circuit_breaker_threshold,
            reset_timeout_seconds=self._config.circuit_breaker_reset_seconds,
        )
        self._metrics = ResilienceMetrics()

    # -- Public accessors ----------------------------------------------------

    @property
    def circuit_breaker(self) -> CircuitBreaker:
        return self._circuit_breaker

    @property
    def metrics(self) -> ResilienceMetrics:
        return self._metrics

    @staticmethod
    def _provider_name(provider: LLMProvider) -> str:
        """Extract a short provider name from the class name."""
        name = type(provider).__name__.lower()
        if "anthropic" in name:
            return "anthropic"
        if "openai" in name:
            return "openai"
        if "gemini" in name:
            return "gemini"
        return name

    # -- LLMProvider interface -----------------------------------------------

    async def complete(
        self,
        system_prompt: str,
        user_message: str,
        max_tokens: int = 2048,
        temperature: float = 0.3,
        json_mode: bool = False,
    ) -> LLMResponse:
        async def _call(provider: LLMProvider) -> LLMResponse:
            return await provider.complete(
                system_prompt, user_message, max_tokens, temperature,
                json_mode=json_mode,
            )

        return await self._execute_with_resilience(_call)

    async def analyze(
        self,
        system_prompt: str,
        data: dict[str, object],
        question: str,
        max_tokens: int = 2048,
    ) -> LLMResponse:
        async def _call(provider: LLMProvider) -> LLMResponse:
            return await provider.analyze(system_prompt, data, question, max_tokens)

        return await self._execute_with_resilience(_call)

    # -- Internal resilience logic ------------------------------------------

    async def _execute_with_resilience(
        self,
        call_fn,  # async callable: (LLMProvider) -> LLMResponse
    ) -> LLMResponse:
        """Orchestrates retry, timeout, circuit breaker, fallback, and metrics."""
        # Killswitch check — instant fail if LLM is disabled (no retries,
        # no timeouts, no circuit breaker probes).  Agents' existing
        # try/except blocks catch this and fall back to heuristics.
        from agenttel_server.platform.llm.killswitch import LLMDisabledError, get_killswitch

        ks = get_killswitch()
        if ks.is_disabled:
            raise LLMDisabledError(ks.reason)

        # If the killswitch just cleared (cooldown probe), also reset the
        # circuit breaker so the probe call actually reaches the provider.
        if self._circuit_breaker.state is CircuitState.OPEN:
            self._circuit_breaker.reset()

        self._metrics.total_calls += 1
        start = time.monotonic()

        # Try the primary provider with retries
        last_exception: Exception | None = None
        for attempt in range(1, self._config.max_retries + 1):
            try:
                self._circuit_breaker.before_call()
            except CircuitBreakerOpenError:
                last_exception = CircuitBreakerOpenError("Circuit breaker is OPEN")
                break

            try:
                response = await asyncio.wait_for(
                    call_fn(self._primary),
                    timeout=self._config.timeout_seconds,
                )
                # Success
                self._circuit_breaker.on_success()
                elapsed_ms = (time.monotonic() - start) * 1000
                response.latency_ms = elapsed_ms

                self._metrics.successful_calls += 1
                self._metrics.total_latency_ms += elapsed_ms
                self._metrics.total_input_tokens += response.usage.get("input_tokens", 0)
                self._metrics.total_output_tokens += response.usage.get("output_tokens", 0)

                # Record usage to DB (fire-and-forget)
                try:
                    from agenttel_server.platform.llm.usage_tracker import record_llm_usage
                    asyncio.get_event_loop().create_task(record_llm_usage(
                        model=response.model or "",
                        provider=self._provider_name(self._primary),
                        input_tokens=response.usage.get("input_tokens", 0),
                        output_tokens=response.usage.get("output_tokens", 0),
                        latency_ms=elapsed_ms,
                        success=True,
                        cache_creation_input_tokens=response.usage.get("cache_creation_input_tokens", 0),
                        cache_read_input_tokens=response.usage.get("cache_read_input_tokens", 0),
                    ))
                except Exception:
                    pass  # non-critical

                return response

            except LLMRefusalError:
                # A refusal is an answer about this one request, not a provider
                # failure: no retry, no killswitch. The provider did respond,
                # so it counts as healthy for the circuit breaker.
                self._circuit_breaker.on_success()
                self._metrics.refused_calls += 1
                logger.warning("LLM declined a request after server-side fallback")
                raise

            except Exception as exc:
                # 401 = bad API key — don't retry, fail immediately
                if _is_auth_error(exc):
                    logger.error(
                        "LLM authentication failed (401) — skipping retries, "
                        "activating killswitch"
                    )
                    last_exception = exc
                    break

                self._circuit_breaker.on_failure()
                last_exception = exc

                if self._circuit_breaker.state is CircuitState.OPEN:
                    self._metrics.circuit_breaker_trips += 1
                    break

                # Retry with exponential backoff + jitter (skip sleep on last attempt)
                if attempt < self._config.max_retries:
                    self._metrics.total_retries += 1
                    delay = min(
                        self._config.base_delay * (2 ** (attempt - 1)),
                        self._config.max_delay,
                    )
                    jitter = random.uniform(0, delay * 0.5)
                    logger.warning(
                        "LLM call attempt %d/%d failed (%s), retrying in %.2fs",
                        attempt,
                        self._config.max_retries,
                        type(exc).__name__,
                        delay + jitter,
                    )
                    await asyncio.sleep(delay + jitter)
                else:
                    # Last attempt exhausted
                    logger.error(
                        "LLM call failed after %d attempts: %s",
                        self._config.max_retries,
                        exc,
                    )

        # Primary exhausted — try fallback if available
        if self._fallback is not None:
            self._metrics.fallback_calls += 1
            logger.info("Attempting fallback LLM provider")
            try:
                response = await asyncio.wait_for(
                    call_fn(self._fallback),
                    timeout=self._config.timeout_seconds,
                )
                elapsed_ms = (time.monotonic() - start) * 1000
                response.latency_ms = elapsed_ms

                self._metrics.successful_calls += 1
                self._metrics.total_latency_ms += elapsed_ms
                self._metrics.total_input_tokens += response.usage.get("input_tokens", 0)
                self._metrics.total_output_tokens += response.usage.get("output_tokens", 0)
                return response
            except Exception as fallback_exc:
                logger.error("Fallback LLM provider also failed: %s", fallback_exc)
                last_exception = fallback_exc

        # Everything failed — activate killswitch so subsequent calls
        # return instantly without retries or timeouts.
        elapsed_ms = (time.monotonic() - start) * 1000
        self._metrics.failed_calls += 1
        self._metrics.total_latency_ms += elapsed_ms

        exc_detail = f"{type(last_exception).__name__}: {last_exception}" if last_exception else "unknown"
        reason = f"All LLM providers exhausted: {exc_detail}"

        # Only trip the killswitch if this provider is still current.
        # A stale provider (from before a config update) must NOT re-disable
        # the killswitch after the user has entered a valid key.
        from agenttel_server.platform.llm.base import get_provider_generation

        if self._generation == get_provider_generation():
            try:
                # Set the flag synchronously so subsequent calls fail instantly,
                # then persist to DB and broadcast WS event asynchronously.
                ks._disabled = True
                ks._reason = reason
                from datetime import datetime, timezone
                ks._disabled_at = datetime.now(timezone.utc)
                logger.error(
                    "LLM killswitch ACTIVATED — agents are running on heuristics only: %s",
                    reason,
                )
                asyncio.get_event_loop().create_task(ks._persist_and_broadcast(reason))
            except Exception:
                pass  # best-effort killswitch activation
        else:
            logger.info("Stale provider (gen %d != %d) — NOT tripping killswitch",
                        self._generation, get_provider_generation())

        raise RuntimeError(reason) from last_exception


def _is_auth_error(exc: Exception) -> bool:
    """Check if exception is an authentication error from any LLM SDK.

    Both ``anthropic.AuthenticationError`` and ``openai.AuthenticationError``
    expose ``status_code = 401``.  Google GenAI SDK raises errors with
    ``code = 401`` or ``code = 403`` for invalid API keys.  This avoids
    importing any SDK in the resilience layer.
    """
    if getattr(exc, "status_code", None) == 401:
        return True
    # Google GenAI SDK uses 'code' attribute for invalid API keys
    code = getattr(exc, "code", None)
    return code in (401, 403)
