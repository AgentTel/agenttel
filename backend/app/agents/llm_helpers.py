"""Helpers for LLM response parsing with Pydantic validation.

Provides two main utilities:

- ``parse_and_validate`` — synchronous JSON parse + Pydantic validation with
  markdown code-fence stripping.  Returns a validated model instance or a
  caller-supplied fallback.
- ``validate_and_retry`` — async wrapper that calls an LLM, validates the
  response, and optionally retries with error feedback on failure.
"""

from __future__ import annotations

import json
import logging
from typing import TypeVar

from pydantic import BaseModel, ValidationError

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


def parse_and_validate(
    raw_content: str,
    schema: type[T],
    fallback: T | None = None,
) -> T | None:
    """Parse JSON from an LLM response and validate against a Pydantic schema.

    Steps:
    1. Strip leading/trailing whitespace.
    2. Remove markdown code fences (````` ```json ... ``` `````) if present.
    3. ``json.loads()`` the result.
    4. Validate the parsed dict with ``schema.model_validate()``.
    5. On *any* failure (parse or validation), return *fallback* (default ``None``).

    Parameters
    ----------
    raw_content:
        The raw string returned by an LLM call (``LLMResponse.content``).
    schema:
        A Pydantic v2 ``BaseModel`` subclass to validate against.
    fallback:
        Value to return when parsing or validation fails.

    Returns
    -------
    A validated instance of *schema*, or *fallback* on failure.
    """
    text = raw_content.strip()

    # Strip markdown code fences
    if text.startswith("```"):
        lines = text.split("\n")
        # Drop first line (```json or ```) and last line (```) if present
        text = "\n".join(lines[1:-1]) if lines[-1].strip() == "```" else "\n".join(lines[1:])

    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        logger.warning("LLM response JSON parse failed: %s", exc)
        return fallback

    try:
        return schema.model_validate(data)
    except ValidationError as exc:
        logger.warning(
            "LLM response validation failed for %s: %s",
            schema.__name__,
            exc,
        )
        return fallback


async def validate_and_retry(
    llm: object,
    system_prompt: str,
    data: dict,
    question: str,
    schema: type[T],
    max_retries: int = 1,
) -> T | None:
    """Call the LLM, validate the response, and retry with error feedback on failure.

    Parameters
    ----------
    llm:
        An object with an ``analyze(system_prompt, data, question)`` async method
        (i.e. an ``LLMProvider`` instance).
    system_prompt:
        System prompt passed to the LLM.
    data:
        Structured data dict passed to the LLM.
    question:
        The question / user prompt.
    schema:
        A Pydantic v2 ``BaseModel`` subclass to validate against.
    max_retries:
        How many *additional* attempts to make after the first failure.

    Returns
    -------
    A validated instance of *schema*, or ``None`` if all attempts fail.
    """
    last_error: str | None = None

    for attempt in range(1 + max_retries):
        try:
            q = question
            if attempt > 0 and last_error:
                q = (
                    question
                    + "\n\nYour previous response had validation errors:\n"
                    + last_error
                    + "\nPlease return valid JSON matching the required format."
                )

            response = await llm.analyze(  # type: ignore[union-attr]
                system_prompt=system_prompt,
                data=data,
                question=q,
            )
            result = parse_and_validate(response.content, schema)
            if result is not None:
                return result
            last_error = "Response did not match the expected JSON schema."
        except Exception as exc:
            logger.warning("LLM call failed (attempt %d): %s", attempt + 1, exc)
            last_error = str(exc)

    return None
