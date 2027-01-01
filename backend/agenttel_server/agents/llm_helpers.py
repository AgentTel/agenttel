"""Helpers for LLM response parsing with Pydantic validation.

Provides utilities for:

- ``parse_and_validate`` — synchronous JSON parse + Pydantic validation with
  markdown code-fence stripping, reading a top-level array as the field a
  schema names for one (``array_field``).  Returns a validated model instance
  or a caller-supplied fallback.
- ``compact_operations`` / ``compact_metrics`` — compact TSV serialization
  for structured data, reducing token usage by ~50% vs JSON.
"""

from __future__ import annotations

import json
import logging
from typing import TypeVar

from pydantic import BaseModel, ValidationError

from agenttel_server.platform.agent_cycle import note_llm_fallback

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


def _array_field(schema: type[BaseModel]) -> str | None:
    """The field a top-level JSON array is read as, for a schema that names one in its ``array_field``
    ClassVar: one whose prompt asks for an array. Any other schema wants the object its prompt asks for,
    so an array fails it."""
    field = getattr(schema, "array_field", None)
    return field if isinstance(field, str) else None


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
    4. A top-level array is the value of the field the schema names in ``array_field``, if it
       names one; its other fields take their defaults. For any other schema it fails step 5.
    5. Validate the result with ``schema.model_validate()``.
    6. On *any* failure (parse or validation), return *fallback* (default ``None``), and count it as the cycle's
       LLM fallback (platform/agent_cycle.py ``note_llm_fallback``, reason ``invalid_reply``).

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
        note_llm_fallback("invalid_reply")
        return fallback

    if isinstance(data, list) and (field := _array_field(schema)) is not None:
        data = {field: data}

    try:
        return schema.model_validate(data)
    except ValidationError as exc:
        logger.warning(
            "LLM response validation failed for %s: %s",
            schema.__name__,
            exc,
        )
        note_llm_fallback("invalid_reply")
        return fallback
