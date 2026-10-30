"""Helpers for LLM response parsing with Pydantic validation.

Provides utilities for:

- ``parse_and_validate`` — synchronous JSON parse + Pydantic validation with
  markdown code-fence stripping.  Returns a validated model instance or a
  caller-supplied fallback.
- ``validate_and_retry`` — async wrapper that calls an LLM, validates the
  response, and optionally retries with error feedback on failure.
- ``compact_operations`` / ``compact_metrics`` — compact TSV serialization
  for structured data, reducing token usage by ~50% vs JSON.
"""

from __future__ import annotations

import json
import logging
from typing import TypeVar

from pydantic import BaseModel, ValidationError

logger = logging.getLogger(__name__)

T = TypeVar("T", bound=BaseModel)


def strip_code_fences(raw_content: str) -> str:
    """Strip leading/trailing whitespace and markdown code fences from LLM output.

    Handles both fenced (```` ```json ... ``` ````) and unfenced responses.
    """
    text = raw_content.strip()
    if text.startswith("```"):
        lines = text.split("\n")
        text = "\n".join(lines[1:-1]) if lines[-1].strip() == "```" else "\n".join(lines[1:])
    return text


# ---------------------------------------------------------------------------
# Compact serialization utilities — reduce token usage for LLM data payloads
# ---------------------------------------------------------------------------

def compact_operations(operations: list[dict]) -> str:
    """Convert operations list to compact TSV for LLM consumption.

    Reduces token usage by ~50% compared to JSON format while remaining
    readable by LLMs.

    Example output::

        service\toperation\terror_rate\tp99_ms\tthroughput
        payment\tPOST /charge\t0.0010\t45\t1200
    """
    if not operations:
        return ""
    header = "service\toperation\terror_rate\tp99_ms\tp50_ms\tthroughput\ttier"
    rows = [header]
    for op in operations:
        rows.append(
            f"{op.get('service', '')}\t"
            f"{op.get('operation', '')}\t"
            f"{float(op.get('error_rate', 0)):.4f}\t"
            f"{float(op.get('latency_p99_ms', 0)):.0f}\t"
            f"{float(op.get('latency_p50_ms', 0)):.0f}\t"
            f"{float(op.get('throughput_rpm', 0)):.0f}\t"
            f"{op.get('tier', 'standard')}"
        )
    return "\n".join(rows)


def _burn_cell(burn: object) -> str:
    """A burn rate for a TSV cell; "-" without requests in the last hour, never 0."""
    return "-" if burn is None else f"{float(burn):.4f}"  # type: ignore[arg-type]


def compact_services(services: list[dict]) -> str:
    """Convert service summaries to compact TSV for LLM consumption."""
    if not services:
        return ""
    header = "service\tzone\tbudget_remaining\tburn_rate\tslo_count"
    rows = [header]
    for svc in services:
        rows.append(
            f"{svc.get('service', '')}\t"
            f"{svc.get('zone', 'green')}\t"
            f"{float(svc.get('min_budget_remaining', 1.0)):.4f}\t"
            f"{_burn_cell(svc.get('max_burn_rate'))}\t"
            f"{int(svc.get('slo_count', 0))}"
        )
    return "\n".join(rows)


def compact_metrics(metrics: list[dict], columns: list[str] | None = None) -> str:
    """Convert a list of metric dicts to compact TSV format.

    Args:
        metrics: List of dicts to serialize.
        columns: Optional list of column names to include. If None, infers from first item.
    """
    if not metrics:
        return ""
    if columns is None:
        columns = list(metrics[0].keys())
    rows = ["\t".join(columns)]
    for m in metrics:
        row_parts = []
        for col in columns:
            val = m.get(col, "")
            if isinstance(val, float):
                row_parts.append(f"{val:.4f}" if abs(val) < 1 else f"{val:.1f}")
            else:
                row_parts.append(str(val))
        rows.append("\t".join(row_parts))
    return "\n".join(rows)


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
    text = strip_code_fences(raw_content)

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
