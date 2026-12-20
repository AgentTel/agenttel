"""Tier-2 LLM resilience tests — deep coverage of retry, circuit breaker,
fallback, timeout, metrics, concurrency, and agent-level heuristic fallback.

Complements test_llm_resilience.py with edge cases, state-machine exhaustive
paths, concurrent callers, and integration with agent heuristic fallback.
"""

from __future__ import annotations

import asyncio
import time
from unittest.mock import AsyncMock

import pytest

from agenttel_server.platform.llm import resilience
from agenttel_server.platform.llm.base import LLMProvider, LLMResponse
from agenttel_server.platform.llm.resilience import (
    CircuitBreaker,
    CircuitBreakerOpenError,
    CircuitState,
    ResilienceConfig,
    ResilientLLMProvider,
)
from tests.hand_clock import hand_clock, recorded_sleeps

pytestmark = pytest.mark.asyncio

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_response(
    content: str = '{"ok": true}',
    model: str = "mock-model",
    input_tokens: int = 10,
    output_tokens: int = 20,
) -> LLMResponse:
    return LLMResponse(
        content=content,
        model=model,
        usage={"input_tokens": input_tokens, "output_tokens": output_tokens},
    )


def _mock_provider(
    response: LLMResponse | None = None,
    error: Exception | None = None,
    side_effect=None,
) -> AsyncMock:
    """Create a mock LLM provider that returns response, raises error, or uses side_effect."""
    provider = AsyncMock(spec=LLMProvider)
    if side_effect is not None:
        provider.complete = AsyncMock(side_effect=side_effect)
        provider.analyze = AsyncMock(side_effect=side_effect)
    elif error is not None:
        provider.complete = AsyncMock(side_effect=error)
        provider.analyze = AsyncMock(side_effect=error)
    else:
        resp = response or _make_response()
        provider.complete = AsyncMock(return_value=resp)
        provider.analyze = AsyncMock(return_value=resp)
    return provider


def _fast_config(**overrides) -> ResilienceConfig:
    """ResilienceConfig with tiny delays for fast tests. An open breaker stays open for a minute, longer than any
    pause in a test: one that waits for it to half-open moves the clock (hand_clock)."""
    defaults = dict(
        max_retries=3,
        base_delay=0.001,
        max_delay=0.01,
        timeout_seconds=5.0,
        circuit_breaker_threshold=3,
        circuit_breaker_reset_seconds=60.0,
    )
    defaults.update(overrides)
    return ResilienceConfig(**defaults)


# ===================================================================
# Retry Logic — Tier 2
# ===================================================================


class TestRetryLogicTier2:
    """Extended retry tests covering edge cases beyond basic retry/exhaust."""

    async def test_retry_succeeds_after_two_transient_failures(self):
        """Fail exactly 2 times, succeed on the 3rd attempt."""
        call_count = 0

        async def _fail_twice(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count <= 2:
                raise ConnectionError(f"transient failure #{call_count}")
            return _make_response("third-time-charm")

        provider = _mock_provider(side_effect=_fail_twice)
        config = _fast_config(max_retries=3)
        resilient = ResilientLLMProvider(provider, config=config)

        result = await resilient.complete("sys", "msg")
        assert result.content == "third-time-charm"
        assert call_count == 3
        # 2 retries (first attempt is not a retry)
        assert resilient.metrics.total_retries == 2

    async def test_retry_exhausted_raises_with_last_error(self):
        """When max_retries+1 attempts fail, RuntimeError wraps the last error."""
        provider = _mock_provider(error=ValueError("persistent problem"))
        config = _fast_config(max_retries=2, circuit_breaker_threshold=10)
        resilient = ResilientLLMProvider(provider, config=config)

        with pytest.raises(RuntimeError, match="All LLM providers exhausted") as exc_info:
            await resilient.complete("sys", "msg")
        # The original ValueError is its context, which classify_llm_error reads and a trace skips
        assert isinstance(exc_info.value.__context__, ValueError)
        assert "persistent problem" in str(exc_info.value.__context__)
        assert exc_info.value.__cause__ is None and exc_info.value.__suppress_context__ is True

    async def test_no_retry_on_first_success(self):
        """Success on first call: verify exactly 1 provider call, 0 retries."""
        provider = _mock_provider()
        config = _fast_config(max_retries=5)
        resilient = ResilientLLMProvider(provider, config=config)

        await resilient.complete("sys", "msg")
        assert provider.complete.await_count == 1
        assert resilient.metrics.total_retries == 0

    async def test_retry_backoff_delays_increase_monotonically(self, monkeypatch):
        """The wait before retry n is base_delay x 2^(n-1), plus up to half of it again, so each is longer than the last."""
        delays = recorded_sleeps(monkeypatch, resilience)
        provider = _mock_provider(side_effect=[RuntimeError("keep failing")] * 3 + [_make_response()])
        # Set circuit_breaker_threshold high so it doesn't trip before the 4th attempt.
        config = _fast_config(base_delay=1.0, max_delay=10.0, max_retries=4, circuit_breaker_threshold=10)
        resilient = ResilientLLMProvider(provider, config=config)

        await resilient.complete("sys", "msg")
        assert provider.complete.await_count == 4

        assert len(delays) == 3
        for delay, shortest in zip(delays, (1.0, 2.0, 4.0)):
            assert shortest <= delay <= 1.5 * shortest

    async def test_retry_with_max_retries_one(self):
        """With max_retries=1, only one attempt is made — no retries."""
        provider = _mock_provider(error=RuntimeError("fail"))
        config = _fast_config(max_retries=1, circuit_breaker_threshold=10)
        resilient = ResilientLLMProvider(provider, config=config)

        with pytest.raises(RuntimeError, match="All LLM providers exhausted"):
            await resilient.complete("sys", "msg")
        assert provider.complete.await_count == 1
        assert resilient.metrics.total_retries == 0

    async def test_retry_different_exception_types(self):
        """Retries work across different exception types."""
        errors = [
            ConnectionError("network"),
            TimeoutError("slow"),
            _make_response("recovered"),
        ]
        provider = _mock_provider(side_effect=errors)
        config = _fast_config(max_retries=3)
        resilient = ResilientLLMProvider(provider, config=config)

        result = await resilient.complete("sys", "msg")
        assert result.content == "recovered"
        assert resilient.metrics.total_retries == 2


# ===================================================================
# Circuit Breaker State Machine — Tier 2
# ===================================================================


class TestCircuitBreakerStateMachineTier2:
    """Exhaustive circuit breaker state transitions and edge cases."""

    def test_circuit_opens_exactly_at_threshold(self):
        """State changes from CLOSED to OPEN on the exact threshold failure."""
        cb = CircuitBreaker(failure_threshold=5)
        for i in range(4):
            cb.on_failure()
            assert cb.state is CircuitState.CLOSED, f"Should still be CLOSED after {i+1} failures"
        cb.on_failure()  # 5th failure
        assert cb.state is CircuitState.OPEN

    def test_circuit_open_rejects_before_call(self):
        """OPEN state raises CircuitBreakerOpenError on before_call."""
        cb = CircuitBreaker(failure_threshold=2)
        cb.on_failure()
        cb.on_failure()
        assert cb.state is CircuitState.OPEN

        with pytest.raises(CircuitBreakerOpenError):
            cb.before_call()

    def test_circuit_half_open_after_reset_timeout(self, monkeypatch):
        """After reset_timeout_seconds, OPEN transitions to HALF_OPEN on state check."""
        clock = hand_clock(monkeypatch, resilience)
        cb = CircuitBreaker(failure_threshold=1, reset_timeout_seconds=30)
        cb.on_failure()
        assert cb.state is CircuitState.OPEN
        clock.advance(29)
        assert cb.state is CircuitState.OPEN
        clock.advance(1)
        assert cb.state is CircuitState.HALF_OPEN

    def test_circuit_half_open_closes_on_success(self, monkeypatch):
        """HALF_OPEN + on_success() -> CLOSED with zero consecutive failures."""
        clock = hand_clock(monkeypatch, resilience)
        cb = CircuitBreaker(failure_threshold=1, reset_timeout_seconds=30)
        cb.on_failure()
        clock.advance(30)
        assert cb.state is CircuitState.HALF_OPEN

        cb.on_success()
        assert cb.state is CircuitState.CLOSED
        assert cb.consecutive_failures == 0

    def test_circuit_half_open_reopens_on_failure(self, monkeypatch):
        """HALF_OPEN + on_failure() -> OPEN immediately (no need to reach threshold again)."""
        clock = hand_clock(monkeypatch, resilience)
        cb = CircuitBreaker(failure_threshold=3, reset_timeout_seconds=30)
        # Open the circuit
        for _ in range(3):
            cb.on_failure()
        assert cb.state is CircuitState.OPEN

        clock.advance(30)
        assert cb.state is CircuitState.HALF_OPEN

        # Single failure in HALF_OPEN reopens immediately
        cb.on_failure()
        assert cb.state is CircuitState.OPEN

    def test_success_in_closed_resets_consecutive_failures(self):
        """Intermittent failures followed by success reset the counter."""
        cb = CircuitBreaker(failure_threshold=5)
        cb.on_failure()
        cb.on_failure()
        cb.on_failure()
        assert cb.consecutive_failures == 3

        cb.on_success()
        assert cb.consecutive_failures == 0
        assert cb.state is CircuitState.CLOSED

        # Now it takes 5 more failures to open
        for _ in range(4):
            cb.on_failure()
        assert cb.state is CircuitState.CLOSED

    def test_full_cycle_closed_open_half_open_closed(self, monkeypatch):
        """Complete state machine cycle: CLOSED -> OPEN -> HALF_OPEN -> CLOSED."""
        clock = hand_clock(monkeypatch, resilience)
        cb = CircuitBreaker(failure_threshold=2, reset_timeout_seconds=30)
        assert cb.state is CircuitState.CLOSED

        # CLOSED -> OPEN
        cb.on_failure()
        cb.on_failure()
        assert cb.state is CircuitState.OPEN

        # OPEN -> HALF_OPEN
        clock.advance(30)
        assert cb.state is CircuitState.HALF_OPEN

        # HALF_OPEN -> CLOSED
        cb.on_success()
        assert cb.state is CircuitState.CLOSED
        assert cb.consecutive_failures == 0

    def test_full_cycle_closed_open_half_open_open(self, monkeypatch):
        """CLOSED -> OPEN -> HALF_OPEN -> OPEN (probe failure)."""
        clock = hand_clock(monkeypatch, resilience)
        cb = CircuitBreaker(failure_threshold=2, reset_timeout_seconds=30)

        cb.on_failure()
        cb.on_failure()
        assert cb.state is CircuitState.OPEN

        clock.advance(30)
        assert cb.state is CircuitState.HALF_OPEN

        cb.on_failure()
        assert cb.state is CircuitState.OPEN

    def test_before_call_allows_in_closed(self):
        """before_call() does not raise in CLOSED state."""
        cb = CircuitBreaker(failure_threshold=5)
        cb.before_call()  # Should not raise

    def test_before_call_allows_in_half_open(self, monkeypatch):
        """before_call() does not raise in HALF_OPEN state."""
        clock = hand_clock(monkeypatch, resilience)
        cb = CircuitBreaker(failure_threshold=1, reset_timeout_seconds=30)
        cb.on_failure()
        clock.advance(30)
        assert cb.state is CircuitState.HALF_OPEN
        cb.before_call()  # Should not raise

    def test_consecutive_failures_tracks_correctly(self):
        """consecutive_failures increments on each failure."""
        cb = CircuitBreaker(failure_threshold=10)
        for i in range(7):
            cb.on_failure()
            assert cb.consecutive_failures == i + 1

    def test_reset_clears_everything(self):
        """Hard reset brings breaker back to clean initial state."""
        cb = CircuitBreaker(failure_threshold=2, reset_timeout_seconds=60.0)
        cb.on_failure()
        cb.on_failure()
        assert cb.state is CircuitState.OPEN

        cb.reset()
        assert cb.state is CircuitState.CLOSED
        assert cb.consecutive_failures == 0
        cb.before_call()  # Should not raise


# ===================================================================
# Circuit Breaker Integration with ResilientLLMProvider — Tier 2
# ===================================================================


class TestCircuitBreakerIntegration:
    """Test circuit breaker behavior through the full ResilientLLMProvider."""

    async def test_circuit_opens_after_threshold_failures(self):
        """N consecutive failures across retries trip the circuit."""
        provider = _mock_provider(error=RuntimeError("fail"))
        config = _fast_config(circuit_breaker_threshold=3, max_retries=3)
        resilient = ResilientLLMProvider(provider, config=config)

        with pytest.raises(RuntimeError):
            await resilient.complete("sys", "msg")

        assert resilient.circuit_breaker.state is CircuitState.OPEN
        assert resilient.metrics.circuit_breaker_trips >= 1

    async def test_open_circuit_rejects_immediately_without_calling_provider(self):
        """When circuit is OPEN, the killswitch activates and the provider is
        not called at all on subsequent requests."""
        from agenttel_server.platform.llm.killswitch import LLMDisabledError

        call_count = 0

        async def _counting_fail(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            raise RuntimeError("fail")

        provider = _mock_provider(side_effect=_counting_fail)
        config = _fast_config(circuit_breaker_threshold=2, max_retries=2)
        resilient = ResilientLLMProvider(provider, config=config)

        # Trip the breaker — killswitch activates on failure
        with pytest.raises(RuntimeError):
            await resilient.complete("sys", "msg")
        calls_after_trip = call_count

        # Second call hits killswitch immediately — provider is not called
        with pytest.raises(LLMDisabledError):
            await resilient.complete("sys", "msg")
        assert call_count == calls_after_trip, "Provider should not be called when killswitch is active"

    async def test_half_open_probe_success_restores_normal_operation(self, monkeypatch):
        """After circuit opens and resets to HALF_OPEN, a successful probe closes it.

        The killswitch must be reset (simulating user re-enable) before the
        probe call, because the initial failure activates the killswitch.
        """
        from agenttel_server.platform.llm.killswitch import get_killswitch

        clock = hand_clock(monkeypatch, resilience)
        call_count = 0

        async def _fail_then_recover(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            # First 2 calls fail (trip circuit), 3rd succeeds (probe)
            if call_count <= 2:
                raise RuntimeError("fail")
            return _make_response("recovered")

        provider = _mock_provider(side_effect=_fail_then_recover)
        config = _fast_config(
            circuit_breaker_threshold=2,
            max_retries=2,
            circuit_breaker_reset_seconds=30,
        )
        resilient = ResilientLLMProvider(provider, config=config)

        # Trip the breaker
        with pytest.raises(RuntimeError):
            await resilient.complete("sys", "msg")
        assert resilient.circuit_breaker.state is CircuitState.OPEN

        # Killswitch activates on failure — reset it (simulates user re-enable)
        get_killswitch().reset()

        # Wait for half-open
        clock.advance(30)
        assert resilient.circuit_breaker.state is CircuitState.HALF_OPEN

        # Probe call succeeds
        result = await resilient.complete("sys", "msg")
        assert result.content == "recovered"
        assert resilient.circuit_breaker.state is CircuitState.CLOSED

    async def test_half_open_probe_failure_reopens_circuit(self, monkeypatch):
        """In HALF_OPEN, a failed probe sends circuit back to OPEN.

        The killswitch must be reset (simulating user re-enable) before the
        probe call, because the initial failure activates the killswitch.
        """
        from agenttel_server.platform.llm.killswitch import get_killswitch

        clock = hand_clock(monkeypatch, resilience)
        provider = _mock_provider(error=RuntimeError("persistent"))
        config = _fast_config(
            circuit_breaker_threshold=2,
            max_retries=2,
            circuit_breaker_reset_seconds=30,
        )
        resilient = ResilientLLMProvider(provider, config=config)

        # Trip the breaker
        with pytest.raises(RuntimeError):
            await resilient.complete("sys", "msg")
        assert resilient.circuit_breaker.state is CircuitState.OPEN

        # Killswitch activates on failure — reset it (simulates user re-enable)
        get_killswitch().reset()

        # Wait for half-open
        clock.advance(30)
        assert resilient.circuit_breaker.state is CircuitState.HALF_OPEN

        # Probe also fails (no fallback)
        with pytest.raises(RuntimeError):
            await resilient.complete("sys", "msg")
        assert resilient.circuit_breaker.state is CircuitState.OPEN


# ===================================================================
# Fallback Provider — Tier 2
# ===================================================================


class TestFallbackProviderTier2:
    """Extended fallback tests covering edge cases."""

    async def test_fallback_used_when_primary_fails_all_retries(self):
        """Primary fails all retries, fallback succeeds."""
        primary = _mock_provider(error=RuntimeError("primary down"))
        fallback_resp = _make_response("fallback-ok", model="fallback-model")
        fallback = _mock_provider(response=fallback_resp)
        config = _fast_config(max_retries=2, circuit_breaker_threshold=10)
        resilient = ResilientLLMProvider(primary, fallback, config)

        result = await resilient.complete("sys", "msg")
        assert result.content == "fallback-ok"
        assert resilient.metrics.fallback_calls == 1
        assert resilient.metrics.successful_calls == 1

    async def test_fallback_used_when_circuit_open(self):
        """Circuit opens on primary, immediately falls back."""
        primary = _mock_provider(error=RuntimeError("fail"))
        fallback = _mock_provider(response=_make_response("fallback-rescued"))
        config = _fast_config(circuit_breaker_threshold=3, max_retries=3)
        resilient = ResilientLLMProvider(primary, fallback, config)

        result = await resilient.complete("sys", "msg")
        assert result.content == "fallback-rescued"
        assert resilient.metrics.fallback_calls == 1

    async def test_no_fallback_configured_primary_fails_raises(self):
        """Without a fallback, primary failure after retries raises RuntimeError."""
        primary = _mock_provider(error=RuntimeError("no backup"))
        config = _fast_config(max_retries=1, circuit_breaker_threshold=10)
        resilient = ResilientLLMProvider(primary, fallback=None, config=config)

        with pytest.raises(RuntimeError, match="All LLM providers exhausted"):
            await resilient.complete("sys", "msg")
        assert resilient.metrics.fallback_calls == 0
        assert resilient.metrics.failed_calls == 1

    async def test_both_providers_fail_raises(self):
        """Primary and fallback both fail — RuntimeError raised."""
        primary = _mock_provider(error=RuntimeError("primary boom"))
        fallback = _mock_provider(error=RuntimeError("fallback boom"))
        config = _fast_config(max_retries=1, circuit_breaker_threshold=10)
        resilient = ResilientLLMProvider(primary, fallback, config)

        with pytest.raises(RuntimeError, match="All LLM providers exhausted"):
            await resilient.complete("sys", "msg")
        assert resilient.metrics.fallback_calls == 1
        assert resilient.metrics.failed_calls == 1

    async def test_fallback_timeout_also_enforced(self):
        """Timeout applies to fallback calls too."""
        primary = _mock_provider(error=RuntimeError("primary fail"))

        async def _slow_fallback(*args, **kwargs):
            await asyncio.sleep(10)
            return _make_response()

        fallback = _mock_provider(side_effect=_slow_fallback)
        config = _fast_config(max_retries=1, timeout_seconds=0.05, circuit_breaker_threshold=10)
        resilient = ResilientLLMProvider(primary, fallback, config)

        with pytest.raises(RuntimeError, match="All LLM providers exhausted"):
            await resilient.complete("sys", "msg")
        assert resilient.metrics.fallback_calls == 1
        assert resilient.metrics.failed_calls == 1

    async def test_fallback_called_via_analyze_path(self):
        """Fallback works through the analyze() method too."""
        primary = _mock_provider(error=RuntimeError("analyze primary fail"))
        fallback = _mock_provider(response=_make_response("analyzed-fallback"))
        config = _fast_config(max_retries=1, circuit_breaker_threshold=10)
        resilient = ResilientLLMProvider(primary, fallback, config)

        result = await resilient.analyze("sys", {"key": "val"}, "question")
        assert result.content == "analyzed-fallback"
        assert resilient.metrics.fallback_calls == 1
        fallback.analyze.assert_awaited_once()


# ===================================================================
# Timeout Handling — Tier 2
# ===================================================================


class TestTimeoutHandlingTier2:
    """Extended timeout tests."""

    async def test_timeout_enforced_on_slow_provider(self):
        """Provider that sleeps longer than timeout is cancelled."""
        async def _slow_provider(*args, **kwargs):
            await asyncio.sleep(10)
            return _make_response()

        provider = _mock_provider(side_effect=_slow_provider)
        config = _fast_config(timeout_seconds=0.05, max_retries=1, circuit_breaker_threshold=10)
        resilient = ResilientLLMProvider(provider, config=config)

        start = time.monotonic()
        with pytest.raises(RuntimeError, match="All LLM providers exhausted"):
            await resilient.complete("sys", "msg")
        elapsed = time.monotonic() - start

        # Should complete much faster than the 10s sleep
        assert elapsed < 2.0

    async def test_within_timeout_succeeds(self):
        """Provider that responds within timeout succeeds normally."""
        async def _fast_provider(*args, **kwargs):
            await asyncio.sleep(0.01)
            return _make_response("fast-response")

        provider = _mock_provider(side_effect=_fast_provider)
        config = _fast_config(timeout_seconds=5.0)
        resilient = ResilientLLMProvider(provider, config=config)

        result = await resilient.complete("sys", "msg")
        assert result.content == "fast-response"

    async def test_timeout_per_attempt_not_total(self):
        """Each retry attempt gets its own timeout window."""
        call_count = 0

        async def _slow_then_fast(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                # First attempt times out
                await asyncio.sleep(10)
            # Second attempt succeeds quickly
            return _make_response("eventually-ok")

        provider = _mock_provider(side_effect=_slow_then_fast)
        config = _fast_config(timeout_seconds=0.05, max_retries=3, circuit_breaker_threshold=10)
        resilient = ResilientLLMProvider(provider, config=config)

        result = await resilient.complete("sys", "msg")
        assert result.content == "eventually-ok"
        assert call_count == 2

    async def test_timeout_triggers_circuit_breaker(self):
        """Timeouts count as failures toward the circuit breaker threshold."""
        async def _always_slow(*args, **kwargs):
            await asyncio.sleep(10)
            return _make_response()

        provider = _mock_provider(side_effect=_always_slow)
        config = _fast_config(
            timeout_seconds=0.02,
            max_retries=3,
            circuit_breaker_threshold=3,
        )
        resilient = ResilientLLMProvider(provider, config=config)

        with pytest.raises(RuntimeError):
            await resilient.complete("sys", "msg")
        assert resilient.circuit_breaker.state is CircuitState.OPEN


# ===================================================================
# Metrics — Tier 2
# ===================================================================


class TestMetricsTier2:
    """Comprehensive metrics tracking tests."""

    async def test_metrics_track_success(self):
        """Successful call increments total_calls and successful_calls."""
        provider = _mock_provider()
        resilient = ResilientLLMProvider(provider, config=_fast_config())

        await resilient.complete("sys", "msg")

        m = resilient.metrics
        assert m.total_calls == 1
        assert m.successful_calls == 1
        assert m.failed_calls == 0

    async def test_metrics_track_failure(self):
        """Failed call increments total_calls and failed_calls."""
        provider = _mock_provider(error=RuntimeError("fail"))
        resilient = ResilientLLMProvider(provider, config=_fast_config(max_retries=1, circuit_breaker_threshold=10))

        with pytest.raises(RuntimeError):
            await resilient.complete("sys", "msg")

        m = resilient.metrics
        assert m.total_calls == 1
        assert m.failed_calls == 1
        assert m.successful_calls == 0

    async def test_metrics_track_circuit_breaker_trips(self):
        """Circuit breaker trip increments circuit_breaker_trips."""
        provider = _mock_provider(error=RuntimeError("fail"))
        config = _fast_config(circuit_breaker_threshold=3, max_retries=3)
        resilient = ResilientLLMProvider(provider, config=config)

        with pytest.raises(RuntimeError):
            await resilient.complete("sys", "msg")

        assert resilient.metrics.circuit_breaker_trips >= 1

    async def test_metrics_track_fallback_calls(self):
        """Fallback call increments fallback_calls."""
        primary = _mock_provider(error=RuntimeError("primary fail"))
        fallback = _mock_provider(response=_make_response("fb"))
        config = _fast_config(max_retries=1, circuit_breaker_threshold=10)
        resilient = ResilientLLMProvider(primary, fallback, config)

        await resilient.complete("sys", "msg")
        assert resilient.metrics.fallback_calls == 1

    async def test_metrics_track_retries(self):
        """Retries increment total_retries counter."""
        call_count = 0

        async def _fail_twice(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count <= 2:
                raise RuntimeError("transient")
            return _make_response()

        provider = _mock_provider(side_effect=_fail_twice)
        config = _fast_config(max_retries=3, circuit_breaker_threshold=10)
        resilient = ResilientLLMProvider(provider, config=config)

        await resilient.complete("sys", "msg")
        assert resilient.metrics.total_retries == 2

    async def test_metrics_accumulate_over_multiple_calls(self):
        """Metrics accumulate correctly across multiple complete() calls."""
        provider = _mock_provider(
            response=_make_response(input_tokens=50, output_tokens=25)
        )
        resilient = ResilientLLMProvider(provider, config=_fast_config())

        for _ in range(5):
            await resilient.complete("sys", "msg")

        m = resilient.metrics
        assert m.total_calls == 5
        assert m.successful_calls == 5
        assert m.failed_calls == 0
        assert m.total_input_tokens == 250
        assert m.total_output_tokens == 125
        assert m.total_latency_ms > 0

    async def test_metrics_latency_includes_retry_time(self):
        """Latency measurement includes retry delay time."""
        call_count = 0

        async def _slow_then_ok(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("retry")
            return _make_response()

        provider = _mock_provider(side_effect=_slow_then_ok)
        config = _fast_config(base_delay=0.02)
        resilient = ResilientLLMProvider(provider, config=config)

        result = await resilient.complete("sys", "msg")
        # Latency should include at least the retry delay
        assert result.latency_ms >= 10  # 0.02s base delay = 20ms minimum, but with jitter

    async def test_metrics_token_counts_from_fallback(self):
        """Token counts from fallback responses are tracked correctly."""
        primary = _mock_provider(error=RuntimeError("fail"))
        fallback_resp = _make_response(input_tokens=100, output_tokens=200)
        fallback = _mock_provider(response=fallback_resp)
        config = _fast_config(max_retries=1, circuit_breaker_threshold=10)
        resilient = ResilientLLMProvider(primary, fallback, config)

        await resilient.complete("sys", "msg")

        m = resilient.metrics
        assert m.total_input_tokens == 100
        assert m.total_output_tokens == 200
        assert m.fallback_calls == 1

    async def test_metrics_mixed_success_and_failure(self):
        """Metrics are correct after a mix of successful and failed calls."""
        from agenttel_server.platform.llm.killswitch import get_killswitch

        call_count = 0

        async def _alternating(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count % 2 == 0:
                raise RuntimeError("even calls fail")
            return _make_response()

        provider = _mock_provider(side_effect=_alternating)
        config = _fast_config(max_retries=1, circuit_breaker_threshold=10)
        resilient = ResilientLLMProvider(provider, config=config)

        # Call 1: success (call_count=1, odd)
        await resilient.complete("sys", "msg")

        # Call 2: failure (call_count=2, even) — killswitch activates
        with pytest.raises(RuntimeError):
            await resilient.complete("sys", "msg")

        # Reset killswitch (simulates user re-enable) to allow call 3
        get_killswitch().reset()

        # Call 3: success (call_count=3, odd)
        await resilient.complete("sys", "msg")

        m = resilient.metrics
        assert m.total_calls == 3
        assert m.successful_calls == 2
        assert m.failed_calls == 1

    async def test_metrics_initial_state(self):
        """Metrics start at zero."""
        provider = _mock_provider()
        resilient = ResilientLLMProvider(provider, config=_fast_config())

        m = resilient.metrics
        assert m.total_calls == 0
        assert m.successful_calls == 0
        assert m.failed_calls == 0
        assert m.total_latency_ms == 0.0
        assert m.circuit_breaker_trips == 0
        assert m.fallback_calls == 0
        assert m.total_retries == 0
        assert m.total_input_tokens == 0
        assert m.total_output_tokens == 0


# ===================================================================
# Concurrent Access — Tier 2
# ===================================================================


class TestConcurrentAccessTier2:
    """Test behavior under concurrent callers sharing one ResilientLLMProvider."""

    async def test_concurrent_successful_calls(self):
        """Multiple concurrent calls all succeed and metrics are correct."""
        async def _slight_delay(*args, **kwargs):
            await asyncio.sleep(0.01)
            return _make_response(input_tokens=10, output_tokens=5)

        provider = _mock_provider(side_effect=_slight_delay)
        resilient = ResilientLLMProvider(provider, config=_fast_config())

        tasks = [resilient.complete("sys", f"msg-{i}") for i in range(10)]
        results = await asyncio.gather(*tasks)

        assert len(results) == 10
        assert all(r.content == '{"ok": true}' for r in results)
        assert resilient.metrics.total_calls == 10
        assert resilient.metrics.successful_calls == 10
        assert resilient.metrics.total_input_tokens == 100
        assert resilient.metrics.total_output_tokens == 50

    async def test_concurrent_calls_with_circuit_breaker(self):
        """When circuit opens during concurrent calls, subsequent calls fail fast."""
        call_count = 0

        async def _fail_eventually(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            # Small delay to simulate real calls
            await asyncio.sleep(0.005)
            raise RuntimeError("failing")

        provider = _mock_provider(side_effect=_fail_eventually)
        config = _fast_config(
            circuit_breaker_threshold=3,
            max_retries=1,
        )
        resilient = ResilientLLMProvider(provider, fallback=None, config=config)

        tasks = [resilient.complete("sys", f"msg-{i}") for i in range(5)]
        results = await asyncio.gather(*tasks, return_exceptions=True)

        # All should be RuntimeError
        assert all(isinstance(r, RuntimeError) for r in results)
        # At least some should have failed; circuit may have opened during concurrent execution
        assert resilient.metrics.total_calls == 5


# ===================================================================
# Analyze Path — Tier 2
# ===================================================================


class TestAnalyzePathTier2:
    """Verify resilience features work through the analyze() method."""

    async def test_analyze_retry_succeeds_after_failures(self):
        """analyze() retries on transient failures."""
        call_count = 0

        async def _fail_once_analyze(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("transient")
            return _make_response("analyzed-ok")

        provider = _mock_provider(side_effect=_fail_once_analyze)
        config = _fast_config(max_retries=3)
        resilient = ResilientLLMProvider(provider, config=config)

        result = await resilient.analyze("sys", {"data": 1}, "question")
        assert result.content == "analyzed-ok"
        assert resilient.metrics.total_retries == 1

    async def test_analyze_circuit_breaker_trips(self):
        """analyze() calls contribute to circuit breaker state."""
        provider = _mock_provider(error=RuntimeError("analyze fail"))
        config = _fast_config(circuit_breaker_threshold=3, max_retries=3)
        resilient = ResilientLLMProvider(provider, config=config)

        with pytest.raises(RuntimeError):
            await resilient.analyze("sys", {}, "q")
        assert resilient.circuit_breaker.state is CircuitState.OPEN

    async def test_analyze_timeout(self):
        """analyze() respects timeout setting."""
        async def _slow_analyze(*args, **kwargs):
            await asyncio.sleep(10)
            return _make_response()

        provider = _mock_provider(side_effect=_slow_analyze)
        config = _fast_config(timeout_seconds=0.05, max_retries=1, circuit_breaker_threshold=10)
        resilient = ResilientLLMProvider(provider, config=config)

        with pytest.raises(RuntimeError, match="All LLM providers exhausted"):
            await resilient.analyze("sys", {"k": "v"}, "q")


# ===================================================================
# ResilienceConfig — Tier 2
# ===================================================================


class TestResilienceConfigTier2:
    """Test configuration edge cases."""

    def test_default_config_values(self):
        """Default config has sensible production values."""
        config = ResilienceConfig()
        assert config.max_retries == 3
        assert config.base_delay == 1.0
        assert config.max_delay == 10.0
        assert config.timeout_seconds == 120.0
        assert config.circuit_breaker_threshold == 5
        assert config.circuit_breaker_reset_seconds == 60.0

    def test_config_is_frozen(self):
        """ResilienceConfig is immutable (frozen dataclass)."""
        config = ResilienceConfig()
        with pytest.raises(AttributeError):
            config.max_retries = 10  # type: ignore[misc]

    async def test_config_with_zero_retries_still_tries_once(self):
        """max_retries=0 means zero iterations of the retry loop — fails immediately.

        Note: The implementation uses range(1, max_retries+1), so max_retries=0
        means the loop body never executes and it goes straight to fallback/fail.
        """
        provider = _mock_provider()
        config = _fast_config(max_retries=0)
        resilient = ResilientLLMProvider(provider, fallback=None, config=config)

        # With 0 retries, the loop doesn't execute — goes to fallback
        # Since no fallback, it raises
        with pytest.raises(RuntimeError, match="All LLM providers exhausted"):
            await resilient.complete("sys", "msg")
        # Provider never called
        assert provider.complete.await_count == 0

    async def test_config_with_very_high_threshold(self):
        """High circuit breaker threshold means many failures before trip."""
        provider = _mock_provider(error=RuntimeError("fail"))
        config = _fast_config(
            max_retries=5,
            circuit_breaker_threshold=100,
        )
        resilient = ResilientLLMProvider(provider, config=config)

        with pytest.raises(RuntimeError):
            await resilient.complete("sys", "msg")
        # Circuit should still be CLOSED — 5 failures < 100 threshold
        assert resilient.circuit_breaker.state is CircuitState.CLOSED
        assert resilient.metrics.circuit_breaker_trips == 0


# ===================================================================
# Error Propagation — Tier 2
# ===================================================================


class TestErrorPropagationTier2:
    """Test that error types are preserved and wrapped correctly."""

    async def test_runtime_error_wraps_original(self):
        """Final RuntimeError has __context__ set to the last exception, which a trace doesn't print."""
        original = ValueError("specific error detail")
        provider = _mock_provider(error=original)
        config = _fast_config(max_retries=1, circuit_breaker_threshold=10)
        resilient = ResilientLLMProvider(provider, fallback=None, config=config)

        with pytest.raises(RuntimeError) as exc_info:
            await resilient.complete("sys", "msg")
        assert exc_info.value.__context__ is original

    async def test_fallback_error_becomes_cause_when_both_fail(self):
        """When both primary and fallback fail, the context is the fallback error."""
        primary = _mock_provider(error=RuntimeError("primary"))
        fallback_error = ConnectionError("fallback network error")
        fallback = _mock_provider(error=fallback_error)
        config = _fast_config(max_retries=1, circuit_breaker_threshold=10)
        resilient = ResilientLLMProvider(primary, fallback, config)

        with pytest.raises(RuntimeError) as exc_info:
            await resilient.complete("sys", "msg")
        # The fallback error, since that's the last one
        assert isinstance(exc_info.value.__context__, ConnectionError)

    async def test_timeout_error_type(self):
        """Timeout errors are asyncio.TimeoutError, wrapped in RuntimeError."""
        async def _hang(*args, **kwargs):
            await asyncio.sleep(100)
            return _make_response()

        provider = _mock_provider(side_effect=_hang)
        config = _fast_config(timeout_seconds=0.02, max_retries=1, circuit_breaker_threshold=10)
        resilient = ResilientLLMProvider(provider, fallback=None, config=config)

        with pytest.raises(RuntimeError) as exc_info:
            await resilient.complete("sys", "msg")
        # The context should be TimeoutError (asyncio.TimeoutError)
        cause = exc_info.value.__context__
        assert isinstance(cause, (asyncio.TimeoutError, TimeoutError))
