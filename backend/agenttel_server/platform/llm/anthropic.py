"""Claude (Anthropic) LLM provider."""

from __future__ import annotations

import json
import logging

import anthropic

from agenttel_server.config import settings
from agenttel_server.platform.llm.base import LLMProvider, LLMResponse

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "claude-sonnet-4-5-20250929"


class AnthropicProvider(LLMProvider):
    """Claude via Anthropic API."""

    def __init__(self) -> None:
        self._client = anthropic.AsyncAnthropic(api_key=settings.llm_api_key)
        self._model = settings.llm_model or DEFAULT_MODEL

    async def complete(
        self,
        system_prompt: str,
        user_message: str,
        max_tokens: int = 2048,
        temperature: float = 0.3,
        json_mode: bool = False,
    ) -> LLMResponse:
        # Claude follows JSON instructions from system prompt; no special mode needed.
        # Use cache_control on system prompt for Anthropic prompt caching.
        # Cached reads cost 0.1x input price (90% discount).
        system_content = [
            {
                "type": "text",
                "text": system_prompt,
                "cache_control": {"type": "ephemeral"},
            }
        ]

        response = await self._client.messages.create(
            model=self._model,
            max_tokens=max_tokens,
            temperature=temperature,
            system=system_content,
            messages=[{"role": "user", "content": user_message}],
        )

        # Extract cache metrics from usage if available
        usage = response.usage
        usage_dict: dict[str, int] = {
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
        }
        # Anthropic returns cache_creation_input_tokens and cache_read_input_tokens
        if hasattr(usage, "cache_creation_input_tokens"):
            usage_dict["cache_creation_input_tokens"] = usage.cache_creation_input_tokens or 0
        if hasattr(usage, "cache_read_input_tokens"):
            usage_dict["cache_read_input_tokens"] = usage.cache_read_input_tokens or 0

        return LLMResponse(
            content=response.content[0].text,
            model=response.model,
            usage=usage_dict,
        )

    async def analyze(
        self,
        system_prompt: str,
        data: dict[str, object],
        question: str,
        max_tokens: int = 2048,
    ) -> LLMResponse:
        user_message = f"Data:\n```json\n{json.dumps(data, default=str)}\n```\n\nQuestion: {question}"
        return await self.complete(system_prompt, user_message, max_tokens)
