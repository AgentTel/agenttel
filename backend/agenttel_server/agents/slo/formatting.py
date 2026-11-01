"""Numbers as people read them, for the SLO agent's reasoning and messages.

These strings are shown as they are on Home, the SLO pages and the audit log,
so a raw float ("P99=658.6329136143916ms") or a sub-millisecond value rounded
to "0ms" reaches the user unchanged. Format at the source.
"""

from __future__ import annotations

import re

from agenttel_server.models.slo import format_ms, format_pct


def format_slo_target(slo_type: str, target: float) -> str:
    """An SLO target or baseline in its unit: "99.90%" or "250 ms"."""
    if slo_type == "availability":
        return format_pct(target)
    return format_ms(target)


# A number with more than 3 decimal places, and the unit after it if any.
_TOO_PRECISE = re.compile(r"(?<![\w.])(\d+\.\d{4,})(\s?(?:ms\b|%))?")


def _tidy(match: re.Match[str]) -> str:
    value = float(match.group(1))
    unit = (match.group(2) or "").strip()
    if unit == "ms":
        return format_ms(value)
    if unit == "%":
        return format_pct(value / 100)
    return f"{value:.3f}".rstrip("0").rstrip(".") if abs(value) < 1 else f"{value:.2f}"


def tidy_numbers(text: str) -> str:
    """Free text (an LLM's reasoning) with over-precise numbers rounded the same
    way: "P99=658.6329136143916ms" reads "P99=659 ms", "97.891234%" reads "97.89%",
    and a bare 0.001234567 reads 0.001. Text the agent wrote itself is unchanged."""
    return _TOO_PRECISE.sub(_tidy, text)
