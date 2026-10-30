"""OpenAI LLM provider, also used for OpenAI-compatible servers (LLM_BASE_URL)."""

from __future__ import annotations

import json
import logging

import openai

from agenttel_server.config import settings
from agenttel_server.platform.llm.base import LLMProvider, LLMResponse
from agenttel_server.platform.llm.base_url import client_url

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gpt-4o"


class OpenAIProvider(LLMProvider):
    """GPT-4 via OpenAI API."""

    def __init__(self) -> None:
        base_url, query = client_url(settings.llm_base_url)
        self._client = openai.AsyncOpenAI(
            api_key=settings.llm_api_key,
            base_url=base_url,  # None = api.openai.com
            default_query=query,
        )
        self._model = settings.llm_model or DEFAULT_MODEL

    async def complete(
        self,
        system_prompt: str,
        user_message: str,
        max_tokens: int = 2048,
        temperature: float = 0.3,
        json_mode: bool = False,
    ) -> LLMResponse:
        kwargs: dict = {
            "model": self._model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_message},
            ],
        }
        if json_mode:
            kwargs["response_format"] = {"type": "json_object"}
        if settings.llm_reasoning_effort:
            kwargs["reasoning_effort"] = settings.llm_reasoning_effort

        response = await self._client.chat.completions.create(**kwargs)
        choice = response.choices[0]
        return LLMResponse(
            content=choice.message.content or "",
            model=response.model or self._model,
            usage={
                "input_tokens": response.usage.prompt_tokens if response.usage else 0,
                "output_tokens": response.usage.completion_tokens if response.usage else 0,
            },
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
