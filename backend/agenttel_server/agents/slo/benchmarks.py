"""SLO Agent benchmarks — industry SLA comparison and dynamic headroom."""

from __future__ import annotations

import math

from agenttel_server.agents.slo.formatting import format_ms, format_pct
from agenttel_server.models.service import service_tier
from agenttel_server.platform.benchmarks import (
    AVAILABILITY_BENCHMARKS,
    LATENCY_BENCHMARKS,
    NINES_TABLE,
    SERVICE_TIER_DEFAULTS,
)


def get_benchmark_for_tier(tier: str) -> dict:
    """Get recommended SLO targets and industry references for a service tier.

    Returns a dict with availability_target, latency_p99_ms, references,
    nines_label, and downtime_month for the given tier.
    """
    tier_key = service_tier(tier) if tier else "standard"
    if tier_key not in SERVICE_TIER_DEFAULTS:
        tier_key = "standard"

    tier_defaults = SERVICE_TIER_DEFAULTS[tier_key]
    avail_benchmarks = AVAILABILITY_BENCHMARKS.get(tier_key, {})
    target = tier_defaults["availability_target"]

    # Find nines label for this target
    label = nines_label(target)

    # Collect references from availability benchmarks
    references: list[str] = list(avail_benchmarks.get("references", []))

    return {
        "availability_target": target,
        "latency_p99_ms": tier_defaults["latency_p99_ms"],
        "references": references,
        "nines_label": label,
        "downtime_month": _downtime_for_target(target),
        "window_days": tier_defaults["window_days"],
        "recommended_framework": tier_defaults.get("recommended_framework", "golden_signals"),
    }


def compare_target_to_industry(
    target: float,
    slo_type: str,
    tier: str,
) -> dict:
    """Compare a proposed SLO target against industry benchmarks.

    Args:
        target: The proposed target value (e.g. 0.999 for availability,
                or 250.0 for latency in ms).
        slo_type: Either "availability" or "latency".
        tier: Service tier ("critical", "standard", "background").

    Returns a dict with vs_industry, industry_typical, industry_range,
    references, and recommendation.
    """
    tier_key = service_tier(tier) if tier else "standard"
    if tier_key not in SERVICE_TIER_DEFAULTS:
        tier_key = "standard"

    if slo_type == "availability":
        return _compare_availability(target, tier_key)
    else:
        return _compare_latency(target, tier_key)


def compute_dynamic_headroom(
    baseline: float,
    variance: float,
    tier: str,
) -> float:
    """Compute dynamic headroom based on variance instead of fixed 3x.

    Headroom scales with variance:
    - Low variance (CV < 0.1)  -> 10% headroom
    - Medium variance (CV 0.1-0.3) -> 20-30% headroom
    - High variance (CV > 0.3) -> 40-50% headroom

    Critical tier gets tighter headroom (less slack) because critical
    services need targets closer to their baselines to catch regressions
    faster. Background tier gets looser headroom.

    Args:
        baseline: The observed baseline value (e.g. error_rate or latency).
        variance: The standard deviation or coefficient of variation of the
                  baseline metric. If 0, defaults to low-variance headroom.
        tier: Service tier ("critical", "standard", "background").

    Returns:
        Headroom as a fraction (e.g. 0.15 for 15% headroom).
    """
    if baseline <= 0:
        return 0.20  # Default 20% for zero baselines

    # Coefficient of variation (normalized variance)
    cv = variance / baseline if baseline > 0 else 0.0

    # Base headroom from variance
    if cv < 0.1:
        base_headroom = 0.10
    elif cv < 0.2:
        base_headroom = 0.15 + (cv - 0.1) * 1.0  # 15% to 25%
    elif cv < 0.3:
        base_headroom = 0.25 + (cv - 0.2) * 1.5  # 25% to 40%
    else:
        base_headroom = min(0.50, 0.40 + (cv - 0.3) * 0.5)  # 40% to 50% max

    # Tier adjustment: critical = tighter, background = looser
    tier_key = service_tier(tier) if tier else "standard"
    tier_multiplier = {
        "critical": 0.75,   # 25% tighter
        "standard": 1.0,    # No adjustment
        "background": 1.25, # 25% looser
    }.get(tier_key, 1.0)

    headroom = base_headroom * tier_multiplier

    # Clamp to reasonable bounds
    return round(max(0.05, min(0.50, headroom)), 4)


def heuristic_availability_target(
    error_rate: float,
    baseline_error_rate: float | None,
    error_stddev: float,
    tier: str,
) -> tuple[float, float]:
    """Availability SLO target for the no-LLM path.

    Returns ``(target, normal_availability)`` as fractions (0.999 = 99.9%).

    Targets come from the operation's *normal* behaviour: when a baseline
    error rate is known it wins over the latest reading, so an operation in
    the middle of an incident is not given its degraded level as a goal.
    With no baseline, the SLO agent passes as ``error_rate`` the rate its
    sample supports at 95% (``sample.error_rate_upper_bound``), not the
    sample's own rate: 0 failures in 182 requests reads as 2.44%, not 0%.

    The target is never above what the operation normally achieves (it would
    burn budget from day one) and never above the tier's ceiling (99.99%
    critical, 99.9% standard, 99% background). In particular an error-free
    operation never gets 100%: that leaves zero error budget.

    At or below 99% normal availability the 99% floor would put the target at
    the baseline itself, burning budget at 1x by design. There the target is
    the baseline minus its headroom, rounded down to a readable 0.5-point step
    (a 97.89% baseline proposes 97.5%), and never below 90%.

    With no baseline the target rests on the sample, and is rounded down onto
    the agent's steps (``snap_availability_target``), so it's never above what
    the sample supports: over 99% to 4 places, at or under it to a 0.5-point
    step. A baseline's target is rounded as it always was.
    """
    normal_error = baseline_error_rate if baseline_error_rate is not None else error_rate
    normal_error = max(0.0, normal_error)
    normal_avail = 1.0 - normal_error

    headroom = compute_dynamic_headroom(normal_error, error_stddev, tier)
    with_headroom = normal_avail - normal_error * headroom

    if baseline_error_rate is None:
        return _from_a_sample(with_headroom, normal_avail, tier), normal_avail

    if normal_avail <= LOW_AVAILABILITY:
        return _readable_step_below(with_headroom, normal_avail), normal_avail

    target = max(LOW_AVAILABILITY, with_headroom)
    ceiling = get_benchmark_for_tier(tier)["availability_target"]
    target = min(target, normal_avail, ceiling)
    # The normal availability as it is: at 99.99%, 4 decimals is the difference between 50% of the
    # budget left and all of it. What shows it rounds it.
    return round(target, 4), normal_avail


# At or below this normal availability, targets are rounded down to readable steps.
LOW_AVAILABILITY = 0.99
AVAILABILITY_STEP = 0.005  # 0.5 percentage points: 97.5%, 98%, 98.5%
AVAILABILITY_FLOOR = 0.90  # the lowest availability target an SLO accepts
# The highest availability target to 4 places: anything higher is 100%, which leaves no budget.
MAX_AVAILABILITY_TARGET = 0.9999
_PLACE = 10_000  # targets are counted in 0.01-point units: 0.9961 is 9961
_LOW_UNITS = round(LOW_AVAILABILITY * _PLACE)
_STEP_UNITS = round(AVAILABILITY_STEP * _PLACE)


def snap_availability_target(value: float, ceiling: float = MAX_AVAILABILITY_TARGET) -> float:
    """The highest availability target on the agent's steps that is at most ``value`` and ``ceiling``:
    over 99%, 4 places (99.61%); at or under it, a 0.5-point step (97.5%, 98%, 98.5%). Rounded down,
    never up, so a target is never above what a sample supports. Every availability target the agent
    gives an operation whose target rests on a sample is on these steps: the heuristics' and the cap's
    go through it, and an LLM's that isn't on them gives way to the heuristics' (``sample.py``)."""
    units = math.floor(round(min(value, ceiling) * _PLACE, 6))
    if units <= _LOW_UNITS:
        units -= units % _STEP_UNITS
    return units / _PLACE


def on_the_steps(value: float) -> bool:
    """Whether ``value``, to 4 places as a card shows it, is on the agent's steps and at least the 90%
    an SLO accepts: 99.61% and 98.5% are, 98.71% isn't."""
    shown = round(value, 4)
    return AVAILABILITY_FLOOR <= shown <= MAX_AVAILABILITY_TARGET and snap_availability_target(shown) == shown


def _from_a_sample(with_headroom: float, supported: float, tier: str) -> float:
    """A target resting on a sample, ``supported`` being 1 - U: rounded down onto the agent's steps,
    under the tier's ceiling over 99%, never under 90%. At or under 99% the headroom keeps it at least
    0.05 points under ``supported``, so the step it rounds down to is under it too."""
    if supported <= LOW_AVAILABILITY:
        return max(AVAILABILITY_FLOOR, snap_availability_target(with_headroom))
    ceiling = get_benchmark_for_tier(tier)["availability_target"]
    return snap_availability_target(min(max(LOW_AVAILABILITY, with_headroom), supported), ceiling)


def _readable_step_below(value: float, baseline: float) -> float:
    """``value`` rounded down to a 0.5-point step, strictly under ``baseline``."""
    steps = math.floor(round(value, 6) / AVAILABILITY_STEP + 1e-9)
    target = steps * AVAILABILITY_STEP
    if target >= baseline:
        target -= AVAILABILITY_STEP
    return round(max(AVAILABILITY_FLOOR, target), 4)


def heuristic_latency_target(
    p99_ms: float,
    baseline_p99_ms: float | None,
    latency_stddev: float,
    tier: str,
) -> tuple[float, float]:
    """Latency (p99) SLO target in ms for the no-LLM path.

    Returns ``(target_ms, normal_p99_ms)``. Like availability, the target is
    based on the normal p99 (the baseline when known), not a spike.
    """
    normal_p99 = baseline_p99_ms if baseline_p99_ms and baseline_p99_ms > 0 else p99_ms
    headroom = compute_dynamic_headroom(normal_p99, latency_stddev, tier)
    return latency_target_ms(normal_p99 * (1.0 + headroom)), normal_p99


def latency_target_ms(value: float) -> float:
    """``value`` rounded up: to 1 ms from 10 ms, 0.1 ms from 1 ms, 0.01 ms below.

    Rounding to whole ms gave a sub-millisecond operation a 0 ms target;
    rounding up keeps the target above the p99 it's built from.
    """
    step = 1.0 if value >= 10 else 0.1 if value >= 1 else 0.01
    return round(math.ceil(value / step - 1e-9) * step, 2)


def nines_label(target: float) -> str:
    """Return human-readable nines label for an availability target.

    Example: 0.999 -> '3 nines (43m 50s downtime/month)'
    """
    if target <= 0 or target >= 1.0:
        return ""

    # Find exact match first
    for entry in NINES_TABLE:
        if abs(entry["target"] - target) < 1e-7:
            return f"{entry['label']} ({entry['downtime_month']} downtime/month)"

    # Find closest match
    closest: dict | None = None
    closest_dist = float("inf")
    for entry in NINES_TABLE:
        dist = abs(entry["target"] - target)
        if dist < closest_dist:
            closest_dist = dist
            closest = entry

    if closest is not None:
        downtime = _downtime_for_target(target)
        return f"~{format_pct(target)} ({downtime} downtime/month)"

    return format_pct(target)


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _downtime_for_target(target: float) -> str:
    """Compute monthly downtime string for an availability target."""
    if target <= 0 or target >= 1.0:
        return "0s"

    # Total seconds in 30 days
    month_seconds = 30 * 24 * 3600
    downtime_seconds = (1.0 - target) * month_seconds

    if downtime_seconds >= 3600:
        hours = int(downtime_seconds // 3600)
        minutes = int((downtime_seconds % 3600) // 60)
        return f"{hours}h {minutes}m"
    elif downtime_seconds >= 60:
        minutes = int(downtime_seconds // 60)
        seconds = int(downtime_seconds % 60)
        return f"{minutes}m {seconds}s"
    else:
        return f"{int(downtime_seconds)}s"


def _compare_availability(target: float, tier: str) -> dict:
    """Compare an availability target against industry benchmarks."""
    benchmarks = AVAILABILITY_BENCHMARKS.get(tier, AVAILABILITY_BENCHMARKS["standard"])
    typical = benchmarks["range"]["typical"]
    range_min = benchmarks["range"]["min"]
    range_max = benchmarks["range"]["aspirational"]
    references = list(benchmarks.get("references", []))

    if target > typical + (range_max - typical) * 0.5:
        vs = "above"
        recommendation = (
            f"Target {format_pct(target)} is above industry typical "
            f"({format_pct(typical)}) for {tier} tier. This is aspirational "
            f"and may be hard to sustain. Ensure your error budget process "
            f"accounts for the reduced margin."
        )
    elif target >= typical - (typical - range_min) * 0.3:
        vs = "at"
        recommendation = (
            f"Target {format_pct(target)} is in line with industry typical "
            f"({format_pct(typical)}) for {tier} tier. This is a well-calibrated target."
        )
    else:
        vs = "below"
        recommendation = (
            f"Target {format_pct(target)} is below industry typical "
            f"({format_pct(typical)}) for {tier} tier. Consider whether this "
            f"is appropriate for the service's user impact."
        )

    return {
        "vs_industry": vs,
        "industry_typical": typical,
        "industry_range": {"min": range_min, "max": range_max},
        "references": references,
        "recommendation": recommendation,
    }


def _compare_latency(target: float, tier: str) -> dict:
    """Compare a latency target against industry benchmarks.

    Uses the api_rest category as default since most SLO latency targets
    apply to API endpoints.
    """
    latency_cat = LATENCY_BENCHMARKS.get("api_rest", {})
    p99_levels = latency_cat.get("p99_ms", {})
    references = list(latency_cat.get("references", []))

    # Adjust thresholds by tier
    tier_multiplier = {
        "critical": 0.5,    # Critical should be faster
        "standard": 1.0,
        "background": 5.0,  # Background can be slower
    }.get(tier, 1.0)

    good_threshold = p99_levels.get("good", 250) * tier_multiplier
    acceptable_threshold = p99_levels.get("acceptable", 500) * tier_multiplier
    degraded_threshold = p99_levels.get("degraded", 1000) * tier_multiplier

    if target <= good_threshold:
        vs = "above"
        recommendation = (
            f"Latency target {format_ms(target)} is better than industry 'good' "
            f"({format_ms(good_threshold)}) for {tier} tier. This is tight but achievable "
            f"if current baselines support it."
        )
    elif target <= acceptable_threshold:
        vs = "at"
        recommendation = (
            f"Latency target {format_ms(target)} is within the 'acceptable' range "
            f"for {tier} tier. This is a balanced target."
        )
    else:
        vs = "below"
        recommendation = (
            f"Latency target {format_ms(target)} exceeds the 'acceptable' threshold "
            f"({format_ms(acceptable_threshold)}) for {tier} tier. Consider whether "
            f"users will tolerate this latency."
        )

    return {
        "vs_industry": vs,
        "industry_typical": acceptable_threshold,
        "industry_range": {"min": good_threshold, "max": degraded_threshold},
        "references": references,
        "recommendation": recommendation,
    }
