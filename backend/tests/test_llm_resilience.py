"""Tests for LLM resilience layer: retry, circuit breaker, fallback, validation."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from agenttel_server.llm.base import LLMResponse
from agenttel_server.llm.resilience import (
    CircuitBreaker,
    CircuitBreakerOpenError,
    CircuitState,
    ResilienceConfig,
    ResilientLLMProvider,
)
from agenttel_server.llm.validation import LLMResponseValidator
from agenttel_server.platform.llm import resilience
from tests.hand_clock import hand_clock, recorded_sleeps

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_response(
    content: str = "ok",
    model: str = "test-model",
    input_tokens: int = 10,
    output_tokens: int = 20,
) -> LLMResponse:
    return LLMResponse(
        content=content,
        model=model,
        usage={"input_tokens": input_tokens, "output_tokens": output_tokens},
    )


def _mock_provider(
    side_effect=None,
    response: LLMResponse | None = None,
) -> AsyncMock:
    """Create a mock LLMProvider with ``complete`` and ``analyze`` methods."""
    provider = AsyncMock()
    resp = response or _make_response()
    if side_effect is not None:
        provider.complete = AsyncMock(side_effect=side_effect)
        provider.analyze = AsyncMock(side_effect=side_effect)
    else:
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
# CircuitBreaker unit tests
# ===================================================================

class TestCircuitBreaker:
    """Unit tests for the CircuitBreaker state machine."""

    def test_initial_state_is_closed(self):
        cb = CircuitBreaker()
        assert cb.state is CircuitState.CLOSED

    def test_stays_closed_below_threshold(self):
        cb = CircuitBreaker(failure_threshold=5)
        for _ in range(4):
            cb.on_failure()
        assert cb.state is CircuitState.CLOSED

    def test_opens_at_threshold(self):
        cb = CircuitBreaker(failure_threshold=3)
        for _ in range(3):
            cb.on_failure()
        assert cb.state is CircuitState.OPEN

    def test_open_rejects_calls(self):
        cb = CircuitBreaker(failure_threshold=2)
        cb.on_failure()
        cb.on_failure()
        assert cb.state is CircuitState.OPEN
        with pytest.raises(CircuitBreakerOpenError):
            cb.before_call()

    def test_open_transitions_to_half_open_after_timeout(self, monkeypatch):
        clock = hand_clock(monkeypatch, resilience)
        cb = CircuitBreaker(failure_threshold=1, reset_timeout_seconds=30)
        cb.on_failure()
        assert cb.state is CircuitState.OPEN
        clock.advance(29)
        assert cb.state is CircuitState.OPEN
        clock.advance(1)
        assert cb.state is CircuitState.HALF_OPEN

    def test_half_open_allows_one_call(self, monkeypatch):
        clock = hand_clock(monkeypatch, resilience)
        cb = CircuitBreaker(failure_threshold=1, reset_timeout_seconds=30)
        cb.on_failure()
        clock.advance(30)
        # Should NOT raise
        cb.before_call()

    def test_half_open_success_closes(self, monkeypatch):
        clock = hand_clock(monkeypatch, resilience)
        cb = CircuitBreaker(failure_threshold=1, reset_timeout_seconds=30)
        cb.on_failure()
        clock.advance(30)
        assert cb.state is CircuitState.HALF_OPEN
        cb.on_success()
        assert cb.state is CircuitState.CLOSED
        assert cb.consecutive_failures == 0

    def test_half_open_failure_reopens(self, monkeypatch):
        clock = hand_clock(monkeypatch, resilience)
        cb = CircuitBreaker(failure_threshold=1, reset_timeout_seconds=30)
        cb.on_failure()
        clock.advance(30)
        assert cb.state is CircuitState.HALF_OPEN
        cb.on_failure()
        assert cb.state is CircuitState.OPEN

    def test_success_resets_failure_count(self):
        cb = CircuitBreaker(failure_threshold=5)
        cb.on_failure()
        cb.on_failure()
        cb.on_success()
        assert cb.consecutive_failures == 0
        assert cb.state is CircuitState.CLOSED

    def test_reset_returns_to_initial(self):
        cb = CircuitBreaker(failure_threshold=1)
        cb.on_failure()
        assert cb.state is CircuitState.OPEN
        cb.reset()
        assert cb.state is CircuitState.CLOSED
        assert cb.consecutive_failures == 0


# ===================================================================
# ResilientLLMProvider tests
# ===================================================================

class TestResilientLLMProviderComplete:
    """Tests for the resilient ``complete()`` path."""

    @pytest.mark.asyncio
    async def test_happy_path(self):
        provider = _mock_provider()
        resilient = ResilientLLMProvider(provider, config=_fast_config())
        result = await resilient.complete("sys", "hello")
        assert result.content == "ok"
        assert result.latency_ms > 0
        provider.complete.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_retry_on_transient_error_then_succeeds(self):
        fail_then_ok = [RuntimeError("transient"), _make_response("recovered")]
        provider = _mock_provider(side_effect=fail_then_ok)
        resilient = ResilientLLMProvider(provider, config=_fast_config())
        result = await resilient.complete("sys", "hello")
        assert result.content == "recovered"
        assert provider.complete.await_count == 2
        assert resilient.metrics.total_retries == 1

    @pytest.mark.asyncio
    async def test_all_retries_exhausted(self):
        provider = _mock_provider(side_effect=RuntimeError("permanent"))
        resilient = ResilientLLMProvider(provider, config=_fast_config())
        with pytest.raises(RuntimeError, match="All LLM providers exhausted"):
            await resilient.complete("sys", "hello")
        assert provider.complete.await_count == 3  # max_retries=3

    @pytest.mark.asyncio
    async def test_exponential_backoff_timing(self, monkeypatch):
        """The wait before each retry doubles, plus up to half of it again."""
        delays = recorded_sleeps(monkeypatch, resilience)
        provider = _mock_provider(side_effect=[RuntimeError("transient"), RuntimeError("transient"), _make_response()])
        config = _fast_config(base_delay=1.0, max_delay=10.0)
        resilient = ResilientLLMProvider(provider, config=config)
        await resilient.complete("sys", "msg")

        assert len(delays) == 2
        assert 1.0 <= delays[0] <= 1.5
        assert 2.0 <= delays[1] <= 3.0

    @pytest.mark.asyncio
    async def test_timeout_enforcement(self):
        async def _slow(*args, **kwargs):
            await asyncio.sleep(10)
            return _make_response()

        provider = _mock_provider(side_effect=_slow)
        config = _fast_config(timeout_seconds=0.05, max_retries=1)
        resilient = ResilientLLMProvider(provider, config=config)
        with pytest.raises(RuntimeError, match="All LLM providers exhausted"):
            await resilient.complete("sys", "hello")

    @pytest.mark.asyncio
    async def test_circuit_breaker_opens_after_threshold(self):
        provider = _mock_provider(side_effect=RuntimeError("fail"))
        config = _fast_config(circuit_breaker_threshold=3, max_retries=3)
        resilient = ResilientLLMProvider(provider, config=config)
        with pytest.raises(RuntimeError):
            await resilient.complete("sys", "hello")
        assert resilient.circuit_breaker.state is CircuitState.OPEN
        assert resilient.metrics.circuit_breaker_trips >= 1

    @pytest.mark.asyncio
    async def test_circuit_breaker_rejects_when_open(self):
        from agenttel_server.platform.llm.killswitch import LLMDisabledError

        provider = _mock_provider(side_effect=RuntimeError("fail"))
        config = _fast_config(circuit_breaker_threshold=2, max_retries=2)
        resilient = ResilientLLMProvider(provider, config=config)

        # First call trips the breaker — killswitch activates
        with pytest.raises(RuntimeError):
            await resilient.complete("sys", "hello")

        # Second call is rejected immediately by the killswitch
        with pytest.raises(LLMDisabledError):
            await resilient.complete("sys", "hello again")

    @pytest.mark.asyncio
    async def test_circuit_breaker_half_open_closes_on_success(self, monkeypatch):
        from agenttel_server.platform.llm.killswitch import get_killswitch

        clock = hand_clock(monkeypatch, resilience)
        call_count = 0

        async def _fail_then_succeed(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count <= 2:
                raise RuntimeError("fail")
            return _make_response("recovered")

        provider = _mock_provider(side_effect=_fail_then_succeed)
        config = _fast_config(
            circuit_breaker_threshold=2,
            circuit_breaker_reset_seconds=30,
            max_retries=2,
        )
        resilient = ResilientLLMProvider(provider, config=config)

        # Trip the breaker — killswitch activates
        with pytest.raises(RuntimeError):
            await resilient.complete("sys", "hello")
        assert resilient.circuit_breaker.state is CircuitState.OPEN

        # Reset killswitch (simulates user re-enable)
        get_killswitch().reset()

        # Wait for half-open
        clock.advance(30)
        assert resilient.circuit_breaker.state is CircuitState.HALF_OPEN

        # Next call succeeds -> closes
        result = await resilient.complete("sys", "hello")
        assert result.content == "recovered"
        assert resilient.circuit_breaker.state is CircuitState.CLOSED


class TestResilientLLMProviderAnalyze:
    """Tests for the resilient ``analyze()`` path."""

    @pytest.mark.asyncio
    async def test_analyze_happy_path(self):
        provider = _mock_provider()
        resilient = ResilientLLMProvider(provider, config=_fast_config())
        result = await resilient.analyze("sys", {"key": "val"}, "what?")
        assert result.content == "ok"
        provider.analyze.assert_awaited_once()

    @pytest.mark.asyncio
    async def test_analyze_retries_on_error(self):
        fail_then_ok = [RuntimeError("oops"), _make_response("analyzed")]
        provider = _mock_provider(side_effect=fail_then_ok)
        resilient = ResilientLLMProvider(provider, config=_fast_config())
        result = await resilient.analyze("sys", {"k": "v"}, "q")
        assert result.content == "analyzed"


class TestFallback:
    """Tests for primary -> fallback failover."""

    @pytest.mark.asyncio
    async def test_fallback_used_when_primary_exhausted(self):
        primary = _mock_provider(side_effect=RuntimeError("primary down"))
        fallback = _mock_provider(response=_make_response("from-fallback"))
        config = _fast_config(circuit_breaker_threshold=3, max_retries=3)
        resilient = ResilientLLMProvider(primary, fallback, config)

        result = await resilient.complete("sys", "hello")
        assert result.content == "from-fallback"
        assert resilient.metrics.fallback_calls == 1

    @pytest.mark.asyncio
    async def test_fallback_also_fails(self):
        primary = _mock_provider(side_effect=RuntimeError("primary down"))
        fallback = _mock_provider(side_effect=RuntimeError("fallback down"))
        config = _fast_config(circuit_breaker_threshold=3, max_retries=3)
        resilient = ResilientLLMProvider(primary, fallback, config)

        with pytest.raises(RuntimeError, match="All LLM providers exhausted"):
            await resilient.complete("sys", "hello")
        assert resilient.metrics.fallback_calls == 1
        assert resilient.metrics.failed_calls == 1

    @pytest.mark.asyncio
    async def test_no_fallback_configured(self):
        primary = _mock_provider(side_effect=RuntimeError("down"))
        config = _fast_config(max_retries=1)
        resilient = ResilientLLMProvider(primary, fallback=None, config=config)
        with pytest.raises(RuntimeError, match="All LLM providers exhausted"):
            await resilient.complete("sys", "hello")
        assert resilient.metrics.fallback_calls == 0


class TestMetrics:
    """Tests for cost tracking and metrics accumulation."""

    @pytest.mark.asyncio
    async def test_cost_tracking_accumulates(self):
        provider = _mock_provider(
            response=_make_response(input_tokens=100, output_tokens=50)
        )
        config = _fast_config()
        resilient = ResilientLLMProvider(provider, config=config)

        await resilient.complete("sys", "call 1")
        await resilient.complete("sys", "call 2")

        assert resilient.metrics.total_input_tokens == 200
        assert resilient.metrics.total_output_tokens == 100

    @pytest.mark.asyncio
    async def test_metrics_track_calls(self):
        call_count = 0

        async def _intermittent(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("oops")
            return _make_response()

        provider = _mock_provider(side_effect=_intermittent)
        config = _fast_config()
        resilient = ResilientLLMProvider(provider, config=config)

        # Call 1: fails first attempt, succeeds on retry
        await resilient.complete("sys", "msg")
        assert resilient.metrics.total_calls == 1
        assert resilient.metrics.successful_calls == 1
        assert resilient.metrics.failed_calls == 0

    @pytest.mark.asyncio
    async def test_metrics_track_failures(self):
        provider = _mock_provider(side_effect=RuntimeError("fail"))
        config = _fast_config(max_retries=1)
        resilient = ResilientLLMProvider(provider, config=config)

        with pytest.raises(RuntimeError):
            await resilient.complete("sys", "msg")

        assert resilient.metrics.total_calls == 1
        assert resilient.metrics.failed_calls == 1
        assert resilient.metrics.successful_calls == 0

    @pytest.mark.asyncio
    async def test_latency_tracked(self):
        provider = _mock_provider()
        resilient = ResilientLLMProvider(provider, config=_fast_config())
        result = await resilient.complete("sys", "msg")
        assert result.latency_ms > 0
        assert resilient.metrics.total_latency_ms > 0


# ===================================================================
# LLMResponseValidator tests
# ===================================================================

class TestLLMResponseValidatorJson:
    """Tests for JSON extraction and validation."""

    def test_valid_bare_json(self):
        resp = _make_response(content='{"status": "ok", "count": 42}')
        parsed = LLMResponseValidator.validate_json_response(resp)
        assert parsed == {"status": "ok", "count": 42}

    def test_json_in_code_block(self):
        resp = _make_response(
            content='Here is the result:\n```json\n{"key": "value"}\n```\nDone.'
        )
        parsed = LLMResponseValidator.validate_json_response(resp)
        assert parsed == {"key": "value"}

    def test_json_in_plain_code_block(self):
        resp = _make_response(content='```\n{"a": 1}\n```')
        parsed = LLMResponseValidator.validate_json_response(resp)
        assert parsed == {"a": 1}

    def test_invalid_json_raises(self):
        resp = _make_response(content="This is not JSON at all")
        with pytest.raises(ValueError, match="not valid JSON"):
            LLMResponseValidator.validate_json_response(resp)

    def test_empty_response_raises(self):
        resp = _make_response(content="")
        with pytest.raises(ValueError, match="empty"):
            LLMResponseValidator.validate_json_response(resp)

    def test_json_array_raises(self):
        resp = _make_response(content='[1, 2, 3]')
        with pytest.raises(ValueError, match="Expected a JSON object"):
            LLMResponseValidator.validate_json_response(resp)

    def test_nested_json(self):
        content = '```json\n{"outer": {"inner": [1, 2]}}\n```'
        resp = _make_response(content=content)
        parsed = LLMResponseValidator.validate_json_response(resp)
        assert parsed == {"outer": {"inner": [1, 2]}}


class TestLLMResponseValidatorNotEmpty:
    """Tests for empty-check validation."""

    def test_non_empty_content(self):
        resp = _make_response(content="Hello world")
        result = LLMResponseValidator.validate_not_empty(resp)
        assert result == "Hello world"

    def test_empty_string_raises(self):
        resp = _make_response(content="")
        with pytest.raises(ValueError, match="empty"):
            LLMResponseValidator.validate_not_empty(resp)

    def test_whitespace_only_raises(self):
        resp = _make_response(content="   \n\t  ")
        with pytest.raises(ValueError, match="empty"):
            LLMResponseValidator.validate_not_empty(resp)


class TestLLMResponseValidatorMaxLength:
    """Tests for maximum length validation."""

    def test_within_limit(self):
        resp = _make_response(content="short")
        result = LLMResponseValidator.validate_max_length(resp, max_chars=100)
        assert result == "short"

    def test_exceeds_limit_raises(self):
        resp = _make_response(content="x" * 200)
        with pytest.raises(ValueError, match="exceeds maximum length"):
            LLMResponseValidator.validate_max_length(resp, max_chars=100)

    def test_exactly_at_limit(self):
        content = "a" * 100
        resp = _make_response(content=content)
        result = LLMResponseValidator.validate_max_length(resp, max_chars=100)
        assert result == content

    def test_default_limit(self):
        resp = _make_response(content="a" * 10001)
        with pytest.raises(ValueError, match="exceeds maximum length"):
            LLMResponseValidator.validate_max_length(resp)
