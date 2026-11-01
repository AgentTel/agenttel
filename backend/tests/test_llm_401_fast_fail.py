"""Tests for 401 AuthenticationError fast-fail in LLM resilience layer."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest

from agenttel_server.llm.base import LLMResponse
from agenttel_server.llm.resilience import (
    ResilienceConfig,
    ResilientLLMProvider,
)
from agenttel_server.platform.llm.resilience import _is_auth_error


def _make_response(content: str = "ok") -> LLMResponse:
    return LLMResponse(
        content=content,
        model="test-model",
        usage={"input_tokens": 10, "output_tokens": 20},
    )


def _mock_provider(side_effect=None, response=None):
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
    defaults = dict(
        max_retries=3,
        base_delay=0.001,
        max_delay=0.01,
        timeout_seconds=5.0,
        circuit_breaker_threshold=3,
        circuit_breaker_reset_seconds=0.05,
    )
    defaults.update(overrides)
    return ResilienceConfig(**defaults)


class _AuthError(Exception):
    """Simulates anthropic.AuthenticationError / openai.AuthenticationError."""

    def __init__(self, message: str = "Invalid API key"):
        self.status_code = 401
        super().__init__(message)


class _RateLimitError(Exception):
    """Simulates a 429 rate limit error."""

    def __init__(self, message: str = "Rate limited"):
        self.status_code = 429
        super().__init__(message)


class TestIsAuthError:
    """Unit tests for _is_auth_error helper."""

    def test_401_error_detected(self):
        assert _is_auth_error(_AuthError()) is True

    def test_429_not_auth_error(self):
        assert _is_auth_error(_RateLimitError()) is False

    def test_plain_exception_not_auth_error(self):
        assert _is_auth_error(RuntimeError("something")) is False

    def test_none_status_code(self):
        exc = RuntimeError("no status code")
        exc.status_code = None  # type: ignore[attr-defined]
        assert _is_auth_error(exc) is False


class TestAuthErrorFastFail:
    """Integration tests: 401 should skip retries and activate killswitch."""

    @pytest.mark.asyncio
    async def test_401_skips_retries(self):
        """A 401 error should NOT be retried — only 1 call to the provider."""
        provider = _mock_provider(side_effect=_AuthError("bad key"))
        config = _fast_config(max_retries=3)
        resilient = ResilientLLMProvider(provider, config=config)

        with pytest.raises(RuntimeError, match="All LLM providers exhausted"):
            await resilient.complete("sys", "hello")

        # Should have called the provider only ONCE (no retries)
        assert provider.complete.await_count == 1

    @pytest.mark.asyncio
    async def test_401_activates_killswitch(self):
        """A 401 should activate the killswitch immediately."""
        from agenttel_server.platform.llm.killswitch import get_killswitch

        ks = get_killswitch()
        assert not ks.is_disabled  # precondition (reset by conftest)

        provider = _mock_provider(side_effect=_AuthError("invalid key"))
        config = _fast_config(max_retries=3)
        resilient = ResilientLLMProvider(provider, config=config)

        with pytest.raises(RuntimeError):
            await resilient.complete("sys", "hello")

        assert ks.is_disabled
        # A reason code and a plain sentence; the provider's text stays in the log.
        assert ks.reason_code == "invalid_key"
        assert ks.reason == "The provider rejected the API key"

    @pytest.mark.asyncio
    async def test_401_primary_not_retried_fallback_still_tried(self):
        """When primary returns 401, it should NOT be retried.
        The fallback IS tried (different provider, potentially different key)."""
        primary = _mock_provider(side_effect=_AuthError("bad key"))
        fallback = _mock_provider(response=_make_response("from-fallback"))
        config = _fast_config(max_retries=3)
        resilient = ResilientLLMProvider(primary, fallback, config)

        # Fallback succeeds, so no RuntimeError raised
        result = await resilient.complete("sys", "hello")
        assert result.content == "from-fallback"

        # Primary was only called ONCE (no retries)
        assert primary.complete.await_count == 1
        # Fallback was used
        assert resilient.metrics.fallback_calls == 1

    @pytest.mark.asyncio
    async def test_429_still_retries(self):
        """A 429 (rate limit) should still be retried normally."""
        call_count = 0

        async def _rate_limit_then_succeed(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count <= 2:
                raise _RateLimitError()
            return _make_response("ok after rate limit")

        provider = _mock_provider(side_effect=_rate_limit_then_succeed)
        config = _fast_config(max_retries=3)
        resilient = ResilientLLMProvider(provider, config=config)

        result = await resilient.complete("sys", "hello")
        assert result.content == "ok after rate limit"
        assert provider.complete.await_count == 3  # 2 failures + 1 success

    @pytest.mark.asyncio
    async def test_transient_error_retried_then_401_fast_fails(self):
        """If first attempt is transient and second is 401, stop immediately."""
        call_count = 0

        async def _transient_then_auth(*args, **kwargs):
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                raise RuntimeError("transient network error")
            raise _AuthError("bad key")

        provider = _mock_provider(side_effect=_transient_then_auth)
        config = _fast_config(max_retries=3)
        resilient = ResilientLLMProvider(provider, config=config)

        with pytest.raises(RuntimeError):
            await resilient.complete("sys", "hello")

        # First attempt: transient (retried), second: 401 (stop)
        assert provider.complete.await_count == 2
