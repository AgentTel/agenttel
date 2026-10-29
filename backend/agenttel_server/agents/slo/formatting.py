"""Numbers as people read them, for the SLO agent's reasoning and messages.

These strings are shown as they are on Home, the SLO pages and the audit log,
so a raw float ("P99=658.6329136143916ms") or a sub-millisecond value rounded
to "0ms" reaches the user unchanged. Format at the source.
"""

from __future__ import annotations

import re


def format_ms(value: float) -> str:
    """A latency: whole ms from 10 ms, 0.1 ms from 1 ms, 0.01 ms below.

    The same steps as ``latency_target_ms``, rounded to nearest rather than up,
    so 658.63 reads "659 ms", 1.27 reads "1.3 ms" and 0.33 reads "0.33 ms". The
    space matches the UI's ``formatMs``, so the agent's text and the screens agree.
    """
    ms = float(value)
    if ms >= 10:
        return f"{ms:.0f} ms"
    if ms >= 1:
        return f"{ms:.1f} ms"
    if ms == 0:
        return "0 ms"
    if ms < 0.005:
        return "<0.01 ms"
    return f"{ms:.2f} ms"


def format_pct(fraction: float) -> str:
    """A fraction as a percentage with 2 decimals: 0.0012 reads "0.12%".

    Tiny non-zero values read "<0.01%" rather than "0.00%", and a value just
    under 1 keeps a third decimal (0.99999 reads "99.999%", not "100.00%").
    """
    pct = float(fraction) * 100
    if 0 < pct < 0.005:
        return "<0.01%"
    text = f"{pct:.2f}"
    if text == "100.00" and pct < 100:
        text = f"{pct:.3f}"
    return f"{text}%"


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
