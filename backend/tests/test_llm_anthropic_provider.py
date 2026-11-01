"""Anthropic provider request shape and refusal handling (SDK 1.x, current models)."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agenttel_server.platform.llm.anthropic import (
    DEFAULT_MODEL,
    FALLBACK_BETA,
    MIN_MAX_TOKENS,
    AnthropicProvider,
)
from agenttel_server.platform.llm.base import LLMProvider, LLMRefusalError, LLMResponse
from agenttel_server.platform.llm.killswitch import get_killswitch
from agenttel_server.platform.llm.resilience import ResilienceConfig, ResilientLLMProvider


def _response(*, stop_reason="end_turn", content=None, stop_details=None, model=DEFAULT_MODEL):
    if content is None:
        content = [
            SimpleNamespace(type="thinking", thinking=""),
            SimpleNamespace(type="text", text='{"ok": true}'),
        ]
    return SimpleNamespace(
        stop_reason=stop_reason,
        stop_details=stop_details,
        content=content,
        model=model,
        usage=SimpleNamespace(
            input_tokens=10,
            output_tokens=20,
            cache_creation_input_tokens=None,
            cache_read_input_tokens=5,
        ),
    )


def _provider(*, model: str = "", effort: str = "", response=None) -> tuple[AnthropicProvider, AsyncMock]:
    with patch("agenttel_server.platform.llm.anthropic.settings") as settings:
        settings.llm_api_key = "sk-ant-test"
        settings.llm_anthropic_base_url = ""
        settings.llm_base_url = ""
        settings.llm_model = model
        settings.llm_reasoning_effort = effort
        provider = AnthropicProvider()
    create = AsyncMock(return_value=response or _response())
    provider._client = MagicMock()
    provider._client.beta.messages.create = create
    return provider, create


async def test_current_model_request_shape():
    provider, create = _provider()

    result = await provider.complete("system prompt", "hello", max_tokens=2048, temperature=0.3)

    kwargs = create.call_args.kwargs
    assert kwargs["model"] == DEFAULT_MODEL == "claude-opus-5-5"
    assert "temperature" not in kwargs
    assert kwargs["output_config"] == {"effort": "medium"}
    assert kwargs["fallbacks"] == "default"
    assert kwargs["betas"] == [FALLBACK_BETA]
    assert kwargs["max_tokens"] >= MIN_MAX_TOKENS
    assert kwargs["system"][0]["cache_control"] == {"type": "ephemeral"}
    # Thinking blocks are skipped; only text is returned.
    assert result.content == '{"ok": true}'
    assert result.usage["cache_creation_input_tokens"] == 0
    assert result.usage["cache_read_input_tokens"] == 5


async def test_configured_effort_is_used_and_invalid_falls_back_to_medium():
    provider, create = _provider(effort="high")
    await provider.complete("s", "u")
    assert create.call_args.kwargs["output_config"] == {"effort": "high"}

    provider, create = _provider(effort="none")
    await provider.complete("s", "u")
    assert create.call_args.kwargs["output_config"] == {"effort": "medium"}


async def test_older_model_gets_a_plain_request():
    provider, create = _provider(model="claude-sonnet-4-5-20250929")

    await provider.complete("s", "u")

    kwargs = create.call_args.kwargs
    assert "output_config" not in kwargs
    assert "fallbacks" not in kwargs
    assert "betas" not in kwargs
    assert "temperature" not in kwargs


async def test_refusal_raises_llm_refusal_error():
    refusal = _response(
        stop_reason="refusal",
        content=[],
        stop_details=SimpleNamespace(category="cyber", explanation="declined"),
    )
    provider, _ = _provider(response=refusal)

    with pytest.raises(LLMRefusalError) as exc_info:
        await provider.complete("s", "u")

    assert exc_info.value.category == "cyber"


class _RefusingProvider(LLMProvider):
    def __init__(self) -> None:
        self.calls = 0

    async def complete(self, system_prompt, user_message, max_tokens=2048, temperature=0.3, json_mode=False) -> LLMResponse:
        self.calls += 1
        raise LLMRefusalError(category="bio")

    async def analyze(self, system_prompt, data, question, max_tokens=2048) -> LLMResponse:
        return await self.complete(system_prompt, question)


async def test_refusal_is_not_retried_and_does_not_trip_killswitch():
    killswitch = get_killswitch()
    killswitch.reset()
    primary = _RefusingProvider()
    resilient = ResilientLLMProvider(primary, config=ResilienceConfig(max_retries=3, base_delay=0.0))

    with pytest.raises(LLMRefusalError):
        await resilient.complete("s", "u")

    assert primary.calls == 1
    assert resilient.metrics.refused_calls == 1
    assert not killswitch.status()["disabled"]
