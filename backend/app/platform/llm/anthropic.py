"""Claude (Anthropic) LLM provider."""

from __future__ import annotations

import json
import logging

import anthropic

from app.config import settings
from app.platform.llm.base import LLMProvider, LLMResponse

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
    ) -> LLMResponse:
        response = await self._client.messages.create(
            model=self._model,
            max_tokens=max_tokens,
            temperature=temperature,
            system=system_prompt,
            messages=[{"role": "user", "content": user_message}],
        )
        return LLMResponse(
            content=response.content[0].text,
            model=response.model,
            usage={
                "input_tokens": response.usage.input_tokens,
                "output_tokens": response.usage.output_tokens,
            },
        )

    async def analyze(
        self,
        system_prompt: str,
        data: dict[str, object],
        question: str,
        max_tokens: int = 2048,
    ) -> LLMResponse:
        user_message = f"Data:\n```json\n{json.dumps(data, default=str, indent=2)}\n```\n\nQuestion: {question}"
        return await self.complete(system_prompt, user_message, max_tokens)
