"""How far an SLO proposal can be trusted: the data behind it, an hourly backtest, a risk.

    hourly SLI readings (reads.baseline_histories, hours with requests, oldest first)
        ├─▶ history_start ──▶ data_hours ──▶ provisional under 24 h (the SLO agent)
        └─▶ met_pct(target)   share of those hours the target would have held in
    one bucket over the baseline, with its histogram (reads.baseline_windows)
        ├─▶ observed_share(target)   the share of requests a latency target would have kept
        └─▶ threshold_floor          the threshold that leaves half the budget on that history
    met_pct + budget left at the observed share + data_hours ──▶ proposal_risk
        risky   under 24 h of data, or the budget nearly spent on that share, whatever met_pct says
        latency, with a share: it decides over the p99 backtest
                roomy with at least half the budget left, otherwise tight
        else    roomy: met_pct ≥ 99 and at least half left. tight: met_pct ≥ 95. risky: otherwise
    target_moved(old, new) ──▶ a re-check moved the target more than 5 %
    headroom_pct(baseline, target) ──▶ the gap between them, in % of the baseline

Pure functions over readings: no storage, no clock. Shared by the SLO agent
(new proposals and the daily re-check) so both say the same thing.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone

from agenttel_server.models.slo import ProposalRisk, SloType
from agenttel_server.models.telemetry_store import SliBucket
from agenttel_server.platform.slo.windows import Counts, budget_remaining
from agenttel_server.platform.telemetry_store.histogram import bucket_index, quantile, weight_above
from agenttel_server.platform.telemetry_store.series import floor_to

FULL_DAY_HOURS = 24.0
ROOMY_MET_PCT = 99.0
TIGHT_MET_PCT = 95.0
ROOMY_BUDGET_LEFT = 0.5
# At or under this, as the red zone starts: accepted, it would be read as spent on its first day.
NEARLY_SPENT = 0.10
MOVE_THRESHOLD = 0.05


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def history_start(
    readings: Iterable[Mapping[str, object]], first_seen: datetime | None, now: datetime,
) -> datetime:
    """When the data behind an operation's numbers begins.

    Its first hour with requests in the readings, or the current hour when it
    has no full hour yet; never before its service was first seen (a store
    older than the service holds nothing about it from before).
    """
    start = floor_to(now, timedelta(hours=1))
    for reading in readings:  # oldest first: the first with a timestamp is the earliest
        try:
            start = min(start, _utc(datetime.fromisoformat(str(reading["timestamp"]))))
            break
        except (KeyError, ValueError):
            continue
    if first_seen is not None:
        start = max(start, _utc(first_seen))
    return start


def data_hours(start: datetime | None, now: datetime) -> float:
    """Hours of data from ``start`` to ``now``, to 0.1 h; 0 without a start."""
    if start is None:
        return 0.0
    return round(max(0.0, (now - _utc(start)).total_seconds() / 3600), 1)


def ratio_met(ratio: float, objective: float) -> bool:
    """Whether a bad ratio is within what an objective allows."""
    return ratio <= (1.0 - objective) + 1e-12


def hour_met(slo_type: SloType | str, target: float, reading: Mapping[str, object]) -> bool | None:
    """Whether one hour stayed within ``target``; None when the hour has no reading for this SLI
    (a latency SLO and an hour without a p99). A latency hour compares buckets: a p99 in the
    threshold's bucket reads a little over a threshold it met, and the budget counts that bucket
    as under it. It's the p99 against the threshold, which is a slow share of 1% only at 99%:
    the backtest is a rough history, and ``observed_share`` is what the budget would see."""
    if SloType(slo_type) == SloType.LATENCY:
        p99 = float(reading.get("latency_p99_ms") or 0.0)  # type: ignore[arg-type]
        return None if p99 <= 0 else bucket_index(p99) <= bucket_index(target)
    error_rate = reading.get("error_rate")
    if error_rate is None:
        return None
    return ratio_met(float(error_rate), target)  # type: ignore[arg-type]


def met_pct(
    readings: Iterable[Mapping[str, object]], slo_type: SloType | str, target: float,
) -> float | None:
    """Share of past hours (percent, 2 decimals) the target would have held in.

    None without a single hour to judge, which is not the same as 0 %.
    """
    met = judged = 0
    for reading in readings:
        ok = hour_met(slo_type, target, reading)
        if ok is None:
            continue
        judged += 1
        met += int(ok)
    return round(met / judged * 100, 2) if judged else None


def observed_share(slo_type: SloType | str, target: float, window: SliBucket | None) -> float | None:
    """The share of a window's requests under a latency proposal's threshold, by the rule its
    budget would use. None for availability, whose share is its baseline, and without a histogram."""
    if SloType(slo_type) != SloType.LATENCY or window is None or not window.latency or window.total <= 0:
        return None
    return round(1.0 - weight_above(window.latency, target) / window.total, 6)


def threshold_floor(window: SliBucket | None, objective: float) -> float | None:
    """The latency that leaves at least half the budget on this window's traffic: the quantile
    1 − (1 − objective) ÷ 2. A threshold at or above it (rounded up) keeps a slow share of at most
    half what's allowed. None without a histogram."""
    if window is None or not window.latency:
        return None
    return quantile(window.latency, 1.0 - (1.0 - objective) / 2.0)


def risk_of(
    slo_type: SloType | str, objective: float, availability: float | None, share: float | None, met: float | None, hours: float,
) -> ProposalRisk:
    """A proposal's risk from what it rests on. Availability's share of good requests is its
    observed baseline, and its hourly backtest measures the same thing. Latency's is its observed
    share: its baseline and backtest are p99s, which say little about a budget off a 99% objective."""
    if SloType(slo_type) == SloType.AVAILABILITY:
        return proposal_risk(objective, availability, met, hours)
    return proposal_risk(objective, share, met, hours, share_decides=share is not None)


def budget_left_at(objective: float, share: float | None) -> float | None:
    """Share of the error budget left if the operation keeps this share of good requests. The
    same rule as the SLO's budget (windows.py), so it matches what the SLO page would show."""
    if share is None or not 0.0 <= share <= 1.0:
        return None
    return budget_remaining(Counts(total=1.0, bad=1.0 - share), objective)


def proposal_risk(
    objective: float,
    share: float | None,
    met: float | None,
    hours: float,
    *,
    share_decides: bool = False,
) -> ProposalRisk:
    """roomy, tight or risky (module docstring)."""
    if hours < FULL_DAY_HOURS:
        return ProposalRisk.RISKY
    left = budget_left_at(objective, share)
    if left is not None and left <= NEARLY_SPENT:
        return ProposalRisk.RISKY
    if share_decides and left is not None:
        return ProposalRisk.ROOMY if left >= ROOMY_BUDGET_LEFT else ProposalRisk.TIGHT
    if met is None:
        return ProposalRisk.RISKY
    if met >= ROOMY_MET_PCT and left is not None and left >= ROOMY_BUDGET_LEFT:
        return ProposalRisk.ROOMY
    if met >= TIGHT_MET_PCT:
        return ProposalRisk.TIGHT
    return ProposalRisk.RISKY


def headroom_pct(slo_type: SloType | str, baseline: float, target: float) -> float:
    """How far the target sits from the observed baseline, in percent of the
    baseline (to 0.1): below the observed availability, or above the observed p99."""
    if baseline <= 0:
        return 0.0
    gap = baseline - target if SloType(slo_type) == SloType.AVAILABILITY else target - baseline
    return round(gap / baseline * 100, 1)


def target_moved(slo_type: SloType | str, old: float, new: float) -> bool:
    """True when a re-check moved a target more than 5 % relative.

    Latency compares the targets themselves (250 ms → 300 ms is 20 %).
    Availability compares the error budgets they allow, 1 − target: 99.9 % →
    99.5 % allows five times the errors, though the targets differ by 0.4 %.
    """
    if SloType(slo_type) == SloType.AVAILABILITY:
        old, new = 1.0 - old, 1.0 - new
    if old <= 0:
        return new > 0
    return abs(new - old) / old > MOVE_THRESHOLD
