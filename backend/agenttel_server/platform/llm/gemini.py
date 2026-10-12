"""Google Gemini LLM provider."""

from __future__ import annotations

import json
import logging

from google import genai
from google.genai import types

from agenttel_server.config import settings
from agenttel_server.platform.llm.base import LLMProvider, LLMResponse

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "gemini-2.5-flash"


class GeminiProvider(LLMProvider):
    """Gemini via Google AI API."""

    def __init__(self) -> None:
        self._client = genai.Client(api_key=settings.llm_api_key)
        self._model = settings.llm_model or DEFAULT_MODEL

    async def complete(
        self,
        system_prompt: str,
        user_message: str,
        max_tokens: int = 2048,
        temperature: float = 0.3,
        json_mode: bool = False,
    ) -> LLMResponse:
        config_kwargs: dict = {
            "system_instruction": system_prompt,
            "max_output_tokens": max_tokens,
            "temperature": temperature,
        }
        if json_mode:
            config_kwargs["response_mime_type"] = "application/json"

        response = await self._client.aio.models.generate_content(
            model=self._model,
            contents=user_message,
            config=types.GenerateContentConfig(**config_kwargs),
        )

        # Extract token usage from response metadata
        usage = response.usage_metadata
        usage_dict: dict[str, int] = {
            "input_tokens": usage.prompt_token_count or 0 if usage else 0,
            "output_tokens": usage.candidates_token_count or 0 if usage else 0,
        }
        # Include cached token info if available
        if usage and hasattr(usage, "cached_content_token_count"):
            cached = usage.cached_content_token_count or 0
            if cached:
                usage_dict["cache_read_input_tokens"] = cached

        return LLMResponse(
            content=response.text or "",
            model=self._model,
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
