"""Numbers as people read them, for the SLO agent's reasoning and messages.

These strings are shown as they are on Home, the SLO pages and the audit log,
so a raw float ("P99=658.6329136143916ms") or a sub-millisecond value rounded
to "0ms" reaches the user unchanged. Format at the source.
"""

from __future__ import annotations

import math
import re
from decimal import ROUND_HALF_UP, Decimal

from agenttel_server.models.slo import format_ms, format_pct


def format_slo_target(slo_type: str, target: float) -> str:
    """An SLO target or baseline in its unit: "99.90%" or "250 ms"."""
    if slo_type == "availability":
        return format_pct(target)
    return format_ms(target)


def _fixed(value: float, digits: int) -> str:
    """``value`` to ``digits`` decimals as the screens' toFixed rounds it: the exact value, a half rounding up."""
    return str(Decimal(value).quantize(Decimal(1).scaleb(-digits), rounding=ROUND_HALF_UP))


def _trimmed(text: str) -> str:
    """A fixed-point figure without the zeros the screens drop: "2.40" reads "2.4", "1.0" reads "1"."""
    return text.rstrip("0").rstrip(".") if "." in text else text


def format_error_rate(fraction: float) -> str:
    """An error rate as the services page shows it (formatPercent): two decimals, "0.10%", and "<0.01%" or
    ">99.99%" for one that would round to a clean 0% or 100% without being it; a dash for no figure."""
    if not math.isfinite(fraction):
        return "—"
    text = _fixed(fraction * 100, 2)
    if 0 < fraction < 1:
        if float(text) >= 100:
            return ">99.99%"
        if float(text) <= 0:
            return "<0.01%"
    return f"{'0.00' if float(text) == 0 else text}%"


def format_p99(ms: float) -> str:
    """A p99 as the services page shows it (formatMs): whole ms from 10 ms, 0.1 ms from 1 ms, 0.01 ms below,
    seconds from a second ("1.7 s", "12.4 s"), whole from a minute ("75 s"), without trailing zeros; a dash for
    no figure."""
    if not math.isfinite(ms) or ms < 0:
        return "—"
    if ms == 0:
        return "0 ms"
    if ms < 0.01:
        return "<0.01 ms"
    if ms >= 999.5:
        # What rounds up to a minute reads as a minute does ("60 s", for 59,960), and 9,950 stays "10 s" (0.1 s
        # would read 9.95 as 9.9)
        whole = ms >= 59_950 or 9_950 <= ms < 10_000
        return f"{_trimmed(_fixed(ms / 1000, 0 if whole else 1))} s"
    return f"{_trimmed(_fixed(ms, 0 if ms >= 10 else 1 if ms >= 1 else 2))} ms"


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
