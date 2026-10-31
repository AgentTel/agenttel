"""Claude (Anthropic) LLM provider."""

from __future__ import annotations

import json
import logging

import anthropic

from agenttel_server.config import settings
from agenttel_server.platform.llm.base import LLMProvider, LLMRefusalError, LLMResponse
from agenttel_server.platform.llm.base_url import anthropic_client_url

logger = logging.getLogger(__name__)

DEFAULT_MODEL = "claude-opus-5-5"
DEFAULT_EFFORT = "medium"
_VALID_EFFORTS = frozenset({"low", "medium", "high", "xhigh", "max"})

# Current Claude models always think before answering, and thinking counts
# toward max_tokens. Callers size max_tokens for the reply alone, so never send
# less than this or the reply gets cut off.
MIN_MAX_TOKENS = 16_000

# Server-side refusal fallback: if a safety classifier declines a request, the
# API re-runs it on Anthropic's recommended model for that refusal category.
FALLBACK_BETA = "server-side-fallback-2026-07-01"

# Models that accept output_config.effort. Older models (Sonnet 4.5,
# Haiku 4.5, ...) reject it, so they get a plain request.
_EFFORT_MODEL_PREFIXES = (
    "claude-opus-5",
    "claude-sonnet-5",
    "claude-haiku-5",
    "claude-fable-5",
    "claude-opus-4-8",
    "claude-opus-4-7",
)

# Models documented to support the "default" server-side fallback form.
_FALLBACK_MODEL_PREFIXES = (
    "claude-opus-5",
    "claude-sonnet-5-5",
    "claude-fable-5-1",
)


def _supports_effort(model: str) -> bool:
    return model.startswith(_EFFORT_MODEL_PREFIXES)


def _supports_fallback(model: str) -> bool:
    return model.startswith(_FALLBACK_MODEL_PREFIXES)


def _resolve_effort(configured: str) -> str:
    effort = configured.strip().lower()
    if not effort:
        return DEFAULT_EFFORT
    if effort not in _VALID_EFFORTS:
        logger.warning(
            "LLM_REASONING_EFFORT=%r is not valid for Anthropic; using %r",
            configured,
            DEFAULT_EFFORT,
        )
        return DEFAULT_EFFORT
    return effort


class AnthropicProvider(LLMProvider):
    """Claude via Anthropic API."""

    def __init__(self) -> None:
        base_url, query = anthropic_client_url(settings.llm_anthropic_base_url)
        if base_url is not None:  # never the URL itself: it can hold a gateway's key
            logger.warning("The Anthropic provider sends the API key to the configured base URL, not to api.anthropic.com")
        elif settings.llm_base_url:
            logger.info("LLM_BASE_URL is the openai provider's: this provider doesn't use it. LLM_ANTHROPIC_BASE_URL is its own")
        self._client = anthropic.AsyncAnthropic(
            api_key=settings.llm_api_key,
            base_url=base_url,  # None = api.anthropic.com, or ANTHROPIC_BASE_URL
            default_query=query,
        )
        self._model = settings.llm_model or DEFAULT_MODEL
        self._effort = _resolve_effort(settings.llm_reasoning_effort)

    @property
    def model(self) -> str:
        return self._model

    @property
    def effort(self) -> str | None:
        return self._effort if _supports_effort(self._model) else None

    async def complete(
        self,
        system_prompt: str,
        user_message: str,
        max_tokens: int = 2048,
        temperature: float = 0.3,
        json_mode: bool = False,
    ) -> LLMResponse:
        # `temperature` is accepted for interface compatibility only: current
        # Claude models reject sampling parameters, and SDK 1.x removed them.
        # Claude follows JSON instructions from the system prompt; no special
        # mode needed.
        # cache_control on the system prompt enables prompt caching.
        request: dict[str, object] = {
            "model": self._model,
            "max_tokens": max(max_tokens, MIN_MAX_TOKENS),
            "system": [
                {
                    "type": "text",
                    "text": system_prompt,
                    "cache_control": {"type": "ephemeral"},
                }
            ],
            "messages": [{"role": "user", "content": user_message}],
        }
        if _supports_effort(self._model):
            request["output_config"] = {"effort": self._effort}
        if _supports_fallback(self._model):
            request["fallbacks"] = "default"
            request["betas"] = [FALLBACK_BETA]

        response = await self._client.beta.messages.create(**request)

        if response.stop_reason == "refusal":
            details = response.stop_details
            raise LLMRefusalError(
                category=getattr(details, "category", None),
                explanation=getattr(details, "explanation", None),
            )

        # The response can start with thinking blocks; read text by type.
        text = "".join(block.text for block in response.content if block.type == "text")
        if response.stop_reason == "max_tokens":
            logger.warning(
                "LLM reply hit max_tokens (%d) on %s; output may be truncated",
                request["max_tokens"],
                response.model,
            )

        usage = response.usage
        usage_dict: dict[str, int] = {
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "cache_creation_input_tokens": usage.cache_creation_input_tokens or 0,
            "cache_read_input_tokens": usage.cache_read_input_tokens or 0,
        }

        return LLMResponse(
            content=text,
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
