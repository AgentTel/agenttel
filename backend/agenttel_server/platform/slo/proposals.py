"""How far an SLO proposal can be trusted: the data behind it, an hourly backtest, a risk.

    hourly SLI readings (reads.baseline_histories, hours with requests, oldest first)
        ├─▶ history_start ──▶ data_hours ──▶ provisional under 24 h (the SLO agent)
        ├─▶ sli_normal_error_rate, sli_normal_p99 ▶ a proposal's normal: the SLI's, as its budget counts,
        │                                            over the server's 7-day baseline window
        └─▶ met_pct(target)   share of those hours the target would have held in
    one bucket over the baseline: a histogram for latency (reads.baseline_windows), counts with
    corrections removed for availability (reads.baseline_counts)
        ├─▶ observed_share(target)   the share of requests the target would have counted as good
        ├─▶ threshold_floor          the threshold that leaves half the budget on that history,
        │                            bounded (raise_cap, enough_to_judge), with what happened in words
        └─▶ availability_note        what an availability target leaves on it, in a sentence
    met_pct + budget left at the observed share + data_hours + enough to judge ──▶ proposal_risk
        risky   under 24 h of data, or the budget nearly spent on that share, whatever met_pct says
        either kind, with a share: it decides over the hourly backtest
                roomy with at least half the budget left and enough requests to judge, otherwise tight
        else    roomy: met_pct ≥ 99 and at least half left. tight: met_pct ≥ 95. risky: otherwise
    target_moved(old, new) ──▶ a re-check moved the target more than 5 %
    headroom_pct(baseline, target) ──▶ the gap between them, in % of the baseline

Pure functions over readings: no storage, no clock. Shared by the SLO agent
(new proposals and the daily re-check) so both say the same thing.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta, timezone
from statistics import median

from agenttel_server.models.slo import (
    ProposalRisk,
    SloType,
    budget_left_rounded_down,
    format_objective,
    format_pct,
)
from agenttel_server.models.telemetry_store import SliBucket
from agenttel_server.platform.benchmarks import (
    PROPOSAL_MIN_ALLOWED_BAD,
    PROPOSAL_RAISE_CAP_X_NORMAL_P99,
)
from agenttel_server.platform.slo.windows import Counts, allowed_bad, budget_remaining
from agenttel_server.platform.telemetry_store.histogram import bucket_index, quantile, weight_above
from agenttel_server.platform.telemetry_store.series import floor_to

FULL_DAY_HOURS = 24.0
ROOMY_MET_PCT = 99.0
TIGHT_MET_PCT = 95.0
ROOMY_BUDGET_LEFT = 0.5
# At or under this, as the red zone starts: accepted, it would be read as spent on its first day.
NEARLY_SPENT = 0.10
MOVE_THRESHOLD = 0.05
# A place of a share is more of a budget the higher the target: the sixth is 1% of 99.99%'s. These leave
# about nothing of the highest target anyone can set, 99.999%, and only a float's noise goes.
AVAILABILITY_SHARE_PLACES = 12
LATENCY_SHARE_PLACES = 6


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


def _sli_median(
    readings: Iterable[Mapping[str, object]], field: str, now: datetime, *, days: float, min_hours: int,
    positive: bool = False,
) -> float | None:
    """The median of one field of the hourly SLI readings over the last ``days``, as the server takes
    its own baselines (sketch_aggregator), but of what an SLO on the operation would count, where
    every span under its name can read better or worse (#353). None under ``min_hours`` hours."""
    since = now - timedelta(days=days)
    values = []
    for reading in readings:
        try:
            if _utc(datetime.fromisoformat(str(reading["timestamp"]))) < since:
                continue
            value = float(reading[field])  # type: ignore[arg-type]
        except (KeyError, TypeError, ValueError):
            continue
        if not positive or value > 0:
            values.append(value)
    return float(median(values)) if len(values) >= min_hours else None


def sli_normal_error_rate(
    readings: Iterable[Mapping[str, object]], now: datetime, *, days: float, min_hours: int,
) -> float | None:
    """An availability proposal's normal: the median hourly error rate of the SLI (``_sli_median``)."""
    return _sli_median(readings, "error_rate", now, days=days, min_hours=min_hours)


def sli_normal_p99(
    readings: Iterable[Mapping[str, object]], now: datetime, *, days: float, min_hours: int,
) -> float | None:
    """A latency proposal's normal: the median hourly p99 of the SLI (``_sli_median``), of hours with one."""
    return _sli_median(readings, "latency_p99_ms", now, days=days, min_hours=min_hours, positive=True)


def data_hours(start: datetime | None, now: datetime) -> float:
    """Hours of data from ``start`` to ``now``, to 0.1 h; 0 without a start. Under a day never
    rounds up to one: 24.0 is what makes a chip stop reading "under 24 h"."""
    if start is None:
        return 0.0
    hours = max(0.0, (now - _utc(start)).total_seconds() / 3600)
    return round(hours, 1) if hours >= FULL_DAY_HOURS else min(round(hours, 1), FULL_DAY_HOURS - 0.1)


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
    """The share of a window's requests that would count as good, by the rule the budget would use:
    those that didn't fail, or those under a latency proposal's threshold. None without requests, or
    a latency window without a histogram."""
    if window is None or window.total <= 0:
        return None
    if SloType(slo_type) == SloType.AVAILABILITY:
        return round(1.0 - min(window.errors, window.total) / window.total, AVAILABILITY_SHARE_PLACES)
    if not window.latency:
        return None
    return round(1.0 - weight_above(window.latency, target) / window.total, LATENCY_SHARE_PLACES)


def threshold_floor(window: SliBucket | None, objective: float) -> float | None:
    """The latency that leaves at least half the budget on this window's traffic: the quantile
    1 − (1 − objective) ÷ 2. A threshold at or above it (rounded up) keeps a slow share of at most
    half what's allowed. None without a histogram."""
    if window is None or not window.latency:
        return None
    return quantile(window.latency, 1.0 - (1.0 - objective) / 2.0)


def enough_to_judge(window: SliBucket | None, objective: float) -> bool:
    """Whether a window has enough requests for its share to mean anything at this objective: with a
    budget of 1.5 requests, one slow request is the whole story. No window read says nothing either way."""
    return window is None or allowed_bad(window.total, objective) >= PROPOSAL_MIN_ALLOWED_BAD


def normal_p99(history: Iterable[Mapping[str, object]], baseline: float | None = None) -> float | None:
    """The operation's normal p99: the median of its hourly p99s, so an outage hour doesn't move it,
    or a known baseline if that's lower, so a slowdown lasting most of the history doesn't read as
    normal. None with neither."""
    p99s = [float(r["latency_p99_ms"]) for r in history if float(r.get("latency_p99_ms") or 0.0) > 0]  # type: ignore[arg-type]
    known = [value for value in (median(p99s) if p99s else None, baseline) if value and value > 0]
    return min(known) if known else None


def raise_cap(history: Iterable[Mapping[str, object]], baseline: float | None = None) -> float | None:
    """How high a proposed threshold may be raised. None with nothing to read normal from."""
    normal = normal_p99(history, baseline)
    return normal * PROPOSAL_RAISE_CAP_X_NORMAL_P99 if normal is not None else None


def is_a_gap(window: SliBucket, floor: float, threshold_ms: float) -> bool:
    """Whether what's over this threshold is a tight mode, with about nothing over the floor. Only
    then would raising past it leave the SLO seeing none of them."""
    if not window.latency:
        return False
    return weight_above(window.latency, floor) <= 0.05 * weight_above(window.latency, threshold_ms)


def slow_mode(window: SliBucket, threshold_ms: float) -> tuple[float, float | None]:
    """What sits over a threshold: its share of the window's requests, and about how long they take."""
    if not window.latency or window.total <= 0:
        return 0.0, None
    limit = bucket_index(threshold_ms)
    over = {index: weight for index, weight in window.latency.items() if index > limit}
    return sum(over.values()) / window.total, quantile(over, 0.5)


def span_words(start: datetime, now: datetime) -> str:
    """A window in words, for a sentence: "the last 14 days", "the last 9 hours". Under a day it
    says only the hours it has: 23.9 h on a card that reads "under 24 h" isn't "the last 24 hours"."""
    hours = max(0.0, (_utc(now) - _utc(start)).total_seconds() / 3600)
    if hours >= 48:
        return f"the last {round(hours / 24)} days"
    whole = max(1, round(hours) if hours >= FULL_DAY_HOURS else math.floor(hours))
    return f"the last {whole} hour{'' if whole == 1 else 's'}"


# What the agent says of a threshold it kept or raised, in fixed shapes, so they can go when a person
# edits the target: then they'd be about a threshold nobody is proposing. Matched on their fixed
# tails: a threshold's decimals are full of full stops.
_FLOOR_NOTES = re.compile(
    r"\s*(?:"
    r"(?:Raised from .*?, as far as the cap allows\.\s*)?[\d.<]+% of requests over .*?"
    r"(?:Raising it far enough to leave half would mean the SLO no longer sees those requests\.|so it isn't raised that far\.)"
    r"|Lowered from .*?, twice the normal p99\."
    r"|Only [\d,]+ requests over .*?That's too few to judge a budget by, so the threshold isn't raised\."
    r"|Raised from .*? to leave at least half the budget over .*?\."
    r"|[\d.]+% leaves \d+% of the budget at the normal .*?, so staying at that rate would turn the zone red\."
    r"|[\d.]+% leaves \d+% of the budget over the last \d+ (?:days|hours?)(?:, so staying at that rate would turn the zone red)?\."
    r")",
)


# What the benchmark comparison concludes, and the chips it can stand beside.
_VERDICTS = {
    "This is tight but achievable if current baselines support it.": {ProposalRisk.TIGHT},
    "This is a well-calibrated target.": {ProposalRisk.ROOMY},
    "This is a balanced target.": {ProposalRisk.ROOMY},
}


def without_verdict(reasoning: str, risk: ProposalRisk | None = None) -> str:
    """Reasoning without a heuristic's verdict that contradicts ``risk``, or any with no risk given:
    when a note says something more exact, or a person chose the target it was about."""
    for verdict, fits in _VERDICTS.items():
        if risk is None or risk not in fits:
            reasoning = reasoning.replace(f" {verdict}", "").replace(verdict, "")
    return reasoning.strip()


def strip_floor_note(reasoning: str) -> str:
    return _FLOOR_NOTES.sub("", reasoning).strip()


def risk_of(
    slo_type: SloType | str, objective: float, availability: float | None, share: float | None, met: float | None, hours: float,
    *, enough_requests: bool = True,
) -> ProposalRisk:
    """A proposal's risk from what it rests on. A share of real requests decides, for either kind:
    it's what the budget would see, and an hourly backtest or a median hides a burst or says little
    off a 99% objective. Without one, the hourly backtest, with availability's observed baseline."""
    if share is not None:
        return proposal_risk(objective, share, met, hours, share_decides=True, enough_requests=enough_requests)
    return proposal_risk(objective, availability if SloType(slo_type) == SloType.AVAILABILITY else None, met, hours)


def budget_left_words(objective: float, share: float | None) -> str:
    """The budget left, as the reason says it and the card shows it: rounded down."""
    return f"{(budget_left_rounded_down(share, objective) or 0.0) * 100:.0f}%"


def availability_note(
    target: float, availability: float | None, window: SliBucket | None = None, now: datetime | None = None,
) -> str | None:
    """What an availability target leaves of its budget, for the card's reasoning. On real requests
    always: "99% leaves 40% of the budget over the last 14 days." Without any, only a warning, at
    10% or less on the normal rate. None with nothing to say, or a target with no budget to leave."""
    share = observed_share(SloType.AVAILABILITY, target, window)
    if share is not None and window is not None and now is not None:
        left = budget_left_as_read(target, share)
        if left is None:
            return None
        red = ", so staying at that rate would turn the zone red" if left <= NEARLY_SPENT else ""
        return f"{format_objective(target)} leaves {budget_left_words(target, share)} of the budget over {span_words(window.start, now)}{red}."
    left = budget_left_as_read(target, availability)
    if availability is None or left is None or left > NEARLY_SPENT:
        return None
    return (
        f"{format_objective(target)} leaves {budget_left_words(target, availability)} "
        f"of the budget at the normal {format_pct(availability)}, so staying at that rate would turn the zone red."
    )


def budget_left_at(objective: float, share: float | None) -> float | None:
    """Share of the error budget left if the operation keeps this share of good requests. The
    same rule as the SLO's budget (windows.py), so it matches what the SLO page would show."""
    if share is None or not 0.0 <= share <= 1.0:
        return None
    return budget_remaining(Counts(total=1.0, bad=1.0 - share), objective)


def budget_left_as_read(objective: float, share: float | None) -> float | None:
    """``budget_left_at`` without a float's noise, for what's compared to a border, so the chip and the
    sentence read one figure: exactly 10% at 99.5% works out at 0.10000000000000087. As near as
    ``budget_left_rounded_down`` comes to a whole percent, so 49.99996% is under half for both."""
    left = budget_left_at(objective, share)
    return round(left, 8) if left is not None else None


def proposal_risk(
    objective: float,
    share: float | None,
    met: float | None,
    hours: float,
    *,
    share_decides: bool = False,
    enough_requests: bool = True,
) -> ProposalRisk:
    """roomy, tight or risky (module docstring)."""
    if hours < FULL_DAY_HOURS:
        return ProposalRisk.RISKY
    left = budget_left_as_read(objective, share)
    if left is not None and left <= NEARLY_SPENT:
        return ProposalRisk.RISKY
    if share_decides and left is not None:
        return ProposalRisk.ROOMY if left >= ROOMY_BUDGET_LEFT and enough_requests else ProposalRisk.TIGHT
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
