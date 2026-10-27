"""Numbers as people read them, for the SLO agent's reasoning and messages.

These strings are shown as they are on Home, the SLO pages and the audit log,
so a raw float ("P99=658.6329136143916ms") or a sub-millisecond value rounded
to "0ms" reaches the user unchanged. Format at the source.
"""

from __future__ import annotations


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
