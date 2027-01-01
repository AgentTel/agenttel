"""Production-grade resilience layer for LLM providers.

Implements retry with exponential backoff, circuit breaker, timeout,
fallback, cost tracking, and observability metrics.
"""

from __future__ import annotations

import asyncio
import enum
import logging
import random
import re
import time
from dataclasses import dataclass

from agenttel_server.models.llm_status import FAILURE_MESSAGES, LlmFailureReason
from agenttel_server.platform import self_telemetry
from agenttel_server.platform.agent_cycle import note_llm_fallback
from agenttel_server.platform.llm.base import (
    LLMProvider,
    LLMRefusalError,
    LLMResponse,
    max_tokens_sent,
    scrub_llm_error,
)
from agenttel_server.platform.llm.killswitch import LLMDisabledError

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

    def max_tokens_sent(self, max_tokens: int) -> int:
        """The most either provider sends: a call may go to the fallback."""
        sent = [max_tokens_sent(self._primary, max_tokens)]
        if self._fallback is not None:
            sent.append(max_tokens_sent(self._fallback, max_tokens))
        return max(sent)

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
        from agenttel_server.platform.llm.killswitch import get_killswitch

        ks = get_killswitch()
        if ks.is_disabled:
            note_llm_fallback("error")  # the provider failed before: this cycle's rules answer
            raise LLMDisabledError(ks.reason, reason_code=ks.reason_code)

        # One span for the call, its retries and its fallback provider (platform/self_telemetry.py): no prompt or
        # reply on it. A call that fails says which way: error.type is its reason code.
        with self_telemetry.inference_span(self._provider_name(self._primary), _model_name(self._primary) or None) as span:
            try:
                return await self._attempts(call_fn, ks, span)
            except LLMRefusalError:
                span.failed("refused")
                note_llm_fallback("error")
                raise
            except Exception as exc:
                span.failed(classify_llm_error(exc)[0])
                note_llm_fallback("error")
                raise

    async def _attempts(self, call_fn, ks, span) -> LLMResponse:  # noqa: ANN001 -- see _execute_with_resilience
        """The primary provider with its retries, then the fallback provider; the killswitch tripped when both fail."""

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
                _note_success(ks)
                self._record_usage(self._primary, elapsed_ms, response)
                self_telemetry.answered(span, self._provider_name(self._primary), response.model, response.usage)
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
                # Whatever logs this error later, with its trace, sees no key.
                scrub_llm_error(exc)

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
                        llm_error_summary(exc),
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
                _note_success(ks)
                self._record_usage(self._fallback, elapsed_ms, response)
                self_telemetry.answered(span, self._provider_name(self._fallback), response.model, response.usage)
                return response
            except Exception as fallback_exc:
                scrub_llm_error(fallback_exc)
                logger.error("Fallback LLM provider also failed: %s", llm_error_summary(fallback_exc))
                last_exception = fallback_exc

        # Everything failed — activate killswitch so subsequent calls
        # return instantly without retries or timeouts.
        elapsed_ms = (time.monotonic() - start) * 1000
        self._metrics.failed_calls += 1
        self._metrics.total_latency_ms += elapsed_ms
        self._record_usage(self._primary, elapsed_ms)  # one row for the call, not one per retry

        # The killswitch, the API and the raised error carry a reason code and a
        # plain sentence; these lines the error's type and status.
        reason_code, message = classify_llm_error(last_exception)

        # Only trip the killswitch if this provider is still current.
        # A stale provider (from before a config update) must NOT re-disable
        # the killswitch after the user has entered a valid key.
        from agenttel_server.platform.llm.base import get_provider_generation

        if self._generation == get_provider_generation():
            try:
                # Set the flag synchronously so subsequent calls fail instantly,
                # then persist to DB and broadcast WS event asynchronously.
                ks.trip(reason_code, message)
                logger.error(
                    "LLM killswitch ACTIVATED (%s) — agents are running on heuristics only: %s",
                    reason_code,
                    llm_error_summary(last_exception),
                )
                ks.persist_in_background()
            except Exception:
                pass  # best-effort killswitch activation
        else:
            logger.info("Stale provider (gen %d != %d) — NOT tripping killswitch",
                        self._generation, get_provider_generation())

        # No trace of this error prints the provider's text, wherever it is logged. It keeps
        # the provider's error as its context, which classify_llm_error reads and a trace skips.
        exhausted = RuntimeError(f"All LLM providers exhausted: {message}")
        exhausted.__context__ = last_exception
        raise exhausted from None

    def _record_usage(self, provider: LLMProvider, elapsed_ms: float, response: LLMResponse | None = None) -> None:
        """Record one call in llm_usage (fire-and-forget): the response's tokens, or a
        failure with no tokens and no cost when ``response`` is None."""
        try:
            from agenttel_server.platform.llm.usage_tracker import record_llm_usage

            usage = response.usage if response is not None else {}
            model = response.model if response is not None else ""
            asyncio.get_event_loop().create_task(record_llm_usage(
                model=model or _model_name(provider),
                provider=self._provider_name(provider),
                input_tokens=usage.get("input_tokens", 0),
                output_tokens=usage.get("output_tokens", 0),
                latency_ms=elapsed_ms,
                success=response is not None,
                cache_creation_input_tokens=usage.get("cache_creation_input_tokens", 0),
                cache_read_input_tokens=usage.get("cache_read_input_tokens", 0),
            ))
        except Exception:
            pass  # non-critical


def _model_name(provider: LLMProvider) -> str:
    """The model a provider is configured with, for a call that got no response to name it."""
    model = getattr(provider, "model", None) or getattr(provider, "_model", None)
    return model if isinstance(model, str) else ""


def _note_success(ks) -> None:
    """A provider answered: record when (in memory) and end any outage. Never raises."""
    try:
        from agenttel_server.platform.llm.usage_tracker import note_llm_success

        note_llm_success()
        ks.note_success()
    except Exception:
        logger.debug("Could not record the LLM success", exc_info=True)


# ---------------------------------------------------------------------------
# Failure classification
# ---------------------------------------------------------------------------

# An explicit quota signal, even on a 429: OpenAI's code and type "insufficient_quota".
_QUOTA_CODES = ("insufficient_quota",)
# Free text that means quota, read only without a status or on a 400/402: a 429's
# text may mention them too (OpenAI's rate limit links to billing, Gemini's says
# "exceeded your current quota" with a retryDelay) and is still a rate limit.
_QUOTA_HINTS = ("quota", "billing", "credit balance", "payment required", "out of credits")
_INVALID_KEY_HINTS = (
    "invalid api key", "invalid x-api-key", "invalid_api_key", "incorrect api key",
    "api key not valid", "api_key_invalid", "authentication", "unauthorized", "unauthenticated",
)
_RATE_LIMIT_HINTS = ("rate limit", "rate_limit", "ratelimit", "too many requests")
_TIMEOUT_HINTS = ("timed out", "timeout")
_UNREACHABLE_HINTS = (
    "connection error", "connection refused", "connecterror", "name or service not known",
    "nodename nor servname", "network is unreachable", "failed to establish", "no route to host",
)
# "Error code: 401", "status 429", "status_code=402": SDKs that wrap a response put it in the text.
_STATUS_IN_TEXT = re.compile(r"(?:error code|status(?:[ _]code)?)\W{0,3}([1-5]\d\d)\b")


def llm_error_summary(exc: BaseException | None) -> str:
    """What these log lines say about a provider's error: its type and status (``AuthenticationError (401)``).

    Never its text: a provider can echo the key in any form, whole or masked.
    """
    if exc is None:
        return "unknown"
    status = _status_code(exc, _error_text(exc))
    return type(exc).__name__ if status is None else f"{type(exc).__name__} ({status})"


def classify_llm_error(exc: BaseException | None) -> tuple[str, str]:
    """Map a provider failure to ``(reason code, plain sentence)``.

    Reason codes are the ``LlmFailureReason`` values: ``invalid_key`` (401/403),
    ``quota`` (402, ``insufficient_quota``, or quota/billing in an error with no
    status or a 400), ``rate_limited`` (any other 429),
    ``unreachable`` (connection errors), ``timeout``, and ``other``. The
    sentence is what users see; the exception's own text never leaves the log.
    Works on any SDK's errors without importing one: it reads the status code
    the way ``_is_auth_error`` does, and follows wrapped causes. A call refused while the killswitch
    pauses calls has the reason it paused for.
    """
    reason = LlmFailureReason.OTHER
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen and len(seen) < 6:
        seen.add(id(current))
        reason = _classify_one(current)
        if reason is not LlmFailureReason.OTHER:
            break
        current = current.__cause__ or current.__context__
    return reason.value, FAILURE_MESSAGES[reason]


def _classify_one(exc: BaseException) -> LlmFailureReason:
    if isinstance(exc, LLMDisabledError) and exc.reason_code:
        try:
            return LlmFailureReason(exc.reason_code)
        except ValueError:
            return LlmFailureReason.OTHER
    text = _error_text(exc)
    status = _status_code(exc, text)
    if status in (401, 403):
        return LlmFailureReason.INVALID_KEY
    if status == 402 or _mentions(text, _QUOTA_CODES):
        return LlmFailureReason.QUOTA
    if status == 429:
        return LlmFailureReason.RATE_LIMITED
    if status in (None, 400) and _mentions(text, _QUOTA_HINTS):  # Anthropic: 400 "credit balance is too low"
        return LlmFailureReason.QUOTA
    if _is_timeout(exc):
        return LlmFailureReason.TIMEOUT
    if _is_connection_error(exc):
        return LlmFailureReason.UNREACHABLE
    # Some providers answer a bad key with 400 (Gemini: "API key not valid").
    if status in (None, 400) and _mentions(text, _INVALID_KEY_HINTS):
        return LlmFailureReason.INVALID_KEY
    if status is None:
        if _mentions(text, _RATE_LIMIT_HINTS):
            return LlmFailureReason.RATE_LIMITED
        if _mentions(text, _TIMEOUT_HINTS):
            return LlmFailureReason.TIMEOUT
        if _mentions(text, _UNREACHABLE_HINTS):
            return LlmFailureReason.UNREACHABLE
    return LlmFailureReason.OTHER


def _status_code(exc: BaseException, text: str) -> int | None:
    """The HTTP status an SDK error carries (``status_code``, Gemini's ``code``, ``response``)."""
    candidates = [getattr(exc, name, None) for name in ("status_code", "code", "status", "http_status")]
    candidates.append(getattr(getattr(exc, "response", None), "status_code", None))
    for value in candidates:
        if isinstance(value, int) and not isinstance(value, bool) and 100 <= value <= 599:
            return value
    match = _STATUS_IN_TEXT.search(text)
    return int(match.group(1)) if match else None


def _error_text(exc: BaseException) -> str:
    parts = [type(exc).__name__, str(exc)]
    for name in ("code", "status", "type"):  # e.g. OpenAI's code "insufficient_quota"
        value = getattr(exc, name, None)
        if isinstance(value, str):
            parts.append(value)
    return " ".join(parts).lower()


def _mentions(text: str, hints: tuple[str, ...]) -> bool:
    return any(hint in text for hint in hints)


def _class_names(exc: BaseException) -> list[str]:
    return [cls.__name__ for cls in type(exc).__mro__]


def _is_timeout(exc: BaseException) -> bool:
    # asyncio.wait_for raises TimeoutError; SDKs raise APITimeoutError, httpx ReadTimeout.
    return isinstance(exc, TimeoutError) or any("Timeout" in name for name in _class_names(exc))


def _is_connection_error(exc: BaseException) -> bool:
    if isinstance(exc, ConnectionError):
        return True
    return any(
        "Connect" in name or name in ("NetworkError", "gaierror") for name in _class_names(exc)
    )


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
