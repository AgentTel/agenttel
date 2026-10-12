"""Validation utilities for LLM responses.

Guards against malformed, empty, or excessively long LLM output before it
reaches business logic.
"""

from __future__ import annotations

import json
import re

from agenttel_server.platform.llm.base import LLMResponse


class LLMResponseValidator:
    """Validates LLM responses before they are consumed by agents."""

    # Regex to match fenced code blocks: ```json ... ``` or ``` ... ```
    _CODE_BLOCK_RE = re.compile(
        r"```(?:json)?\s*\n?(.*?)```",
        re.DOTALL,
    )

    @staticmethod
    def validate_json_response(response: LLMResponse) -> dict:
        """Extract and validate JSON from an LLM response.

        Handles common LLM quirks:
        - Response wrapped in markdown code fences (``\\`json ... \\```)
        - Bare JSON without fences

        Returns the parsed ``dict``.
        Raises ``ValueError`` with a descriptive message on failure.
        """
        content = response.content.strip()
        if not content:
            raise ValueError("LLM response is empty; expected JSON")

        # Try to extract from a fenced code block first
        match = LLMResponseValidator._CODE_BLOCK_RE.search(content)
        text_to_parse = match.group(1).strip() if match else content

        try:
            parsed = json.loads(text_to_parse)
        except json.JSONDecodeError as exc:
            raise ValueError(
                f"LLM response is not valid JSON: {exc}. "
                f"Raw content (first 500 chars): {content[:500]}"
            ) from exc

        if not isinstance(parsed, dict):
            raise ValueError(
                f"Expected a JSON object (dict), got {type(parsed).__name__}"
            )
        return parsed

    @staticmethod
    def validate_not_empty(response: LLMResponse) -> str:
        """Ensure the response content is not empty or whitespace-only.

        Returns the stripped content string.
        Raises ``ValueError`` if empty.
        """
        content = response.content.strip()
        if not content:
            raise ValueError("LLM response is empty or whitespace-only")
        return content

    @staticmethod
    def validate_max_length(response: LLMResponse, max_chars: int = 10000) -> str:
        """Ensure the response does not exceed *max_chars* characters.

        Excessively long output is often a hallucination indicator.

        Returns the content string.
        Raises ``ValueError`` if the content exceeds the limit.
        """
        content = response.content
        if len(content) > max_chars:
            raise ValueError(
                f"LLM response exceeds maximum length ({len(content)} > {max_chars} chars). "
                f"This may indicate hallucination."
            )
        return content
