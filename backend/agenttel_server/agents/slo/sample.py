"""How much data an operation needs before the SLO agent proposes an SLO for it.

    baseline? ──yes──▶ propose as usual (a server median-of-hourly baseline needs
       │                24 hours of data; an SDK baseline counts as history too)
       no
       │
    spans in the window ≥ MIN_PROPOSAL_SPANS? ──no──▶ no proposal yet
       │
      yes
       ▼
    propose; under 24 hours of data it is provisional: the proposal's
    ``provisional`` flag is set and confidence ≤ PROVISIONAL_MAX_CONFIDENCE

Provisional is a field, not a sentence in the reasoning: the agent re-checks
pending proposals daily and clears it once a day of data is in, so the
reasoning keeps only the evidence (``strip_provisional``).

"The window" is the streaming aggregator's: the server counts spans over its last
AGGREGATE_WINDOW_BUCKETS minutes (``computed_span_count``). Until its first count
arrives (under a minute after the first spans) the sample is 0: throughput
estimated from a few seconds of arrivals would let a proposal through on almost
no data. Only with streaming error rates off, so that no count ever comes, does
throughput × the same window stand in for it.

An availability target with no baseline error rate rests on the store's own sample:

    the sample ──▶ the SLI's requests and failures so far (sli_requests, sli_errors), else the
       │           aggregator window's spans at their error rate (``availability_sample``)
       ▼
    U, L = 95% upper and lower bounds on its error rate that hold however often the growing sample is
       │   read (a confidence sequence, ``error_rate_upper_bound``; 0 failures: U about 4.5/n)
       ├─▶ the heuristics build the target from U, not from the point estimate: one that leaves at
       │   least half the budget at U (``benchmarks.half_budget_target``)
       ├─▶ every availability proposal, an LLM's too, is capped at the highest target on the agent's
       │   steps at or under 1 − U (``supported_availability``, ``cap_to_sample``)
       ├─▶ an LLM's target stands only on those steps and at or under the tier's ceiling, or over a
       │   cap under that ceiling that is the most 1 − U allows to 0.01 points; any other gives way to
       │   the heuristics' proposal (``stands_on_the_steps``)
       └─▶ no new proposal until the sample decides it (``sample_decides``):
             1 − U at or above the tier's lowest typical target (99.9% critical, 99.5% standard,
               95% background): the operation meets it
             1 − L below it: the operation doesn't, and the card waits until the target from U
               is within one 0.5-point step of the target from the measured rate
             neither: no card; one failing at about that line almost always waits for its baseline

An availability target on a baseline error rate (the SDK's, or the SLI's own after a day of readings)
is held to ``baseline_bound``, an LLM's too: the tier's ceiling, or the target that leaves half the
error budget at the normal error rate where that is lower, as the heuristics hold their own
(``held_to_the_baseline``).

Zero failures in 182 requests doesn't say 99.9%: even for one look at it, at 95% it says at least
98.36%. Proposing 98% would rest on the sample's size, not the operation, and an accepted SLO stays
where it was set, so the proposal waits rather than offer a target that low. Below the tier's range
the same holds for the bound's width: 3 failures in 90 requests, a measured 96.7%, support no
target an SLO accepts, and 16 in 1,000 would make 93.5% where the measured rate makes 96.5%, so that
card waits until the bound is narrow enough that more data would raise its target by a step at most.

The sample is read every cycle as it grows, about 120 times an hour, and a pending card on under a
day of data is re-checked hourly (``recheck.SAMPLE_RECHECK_EVERY``): when a card appears and what it
says are chosen by the data. A bound that holds at 95% for one look (Clopper-Pearson) doesn't hold
for the first of many. In simulation, with that bound an operation failing exactly at a standard-tier
operation's 99.5% was given a card in about half of six-hour runs, some as low as 90%; with that bound
for the targets alone, an operation failing 0.4% got a first card it doesn't meet in 8% of runs. U
and L are a confidence sequence (Howard, Ramdas, McAuliffe and Sekhon, "Time-uniform, nonparametric,
nonasymptotic confidence sequences", Annals of Statistics 49(2), 2021): the chance that the true
rate is ever outside them, at any of the looks, is at most 5% each way, so a target from U is met at
95% whenever a person accepts it. With no failures the sample decides at 4,512 requests for a
critical-tier operation, 901 standard and 88 background, and the target rises with each hourly
re-check as the sample grows, until it follows the baseline once there is one.

The guides give the idea, not the figures. The SRE Workbook (ch. 2, Implementing SLOs) starts from
current performance only with a data source behind it, and notes that a client sending very few
requests reads as either 100% available or very poor. The SRE Book (ch. 4) would start loose and
tighten, but an accepted SLO's target changes only when a person changes it. Dash0's SLO docs: a
success ratio "means something very different across 4 events than across 40,000", and a target goes
slightly below what the service achieved over recent weeks.
"""

from __future__ import annotations

import math
import re
from bisect import bisect_right
from collections.abc import Mapping
from functools import lru_cache

from agenttel_server.agents.slo.benchmarks import (
    AVAILABILITY_STEP,
    get_benchmark_for_tier,
    half_budget_target,
    heuristic_availability_target,
    on_the_steps,
    snap_availability_target,
)
from agenttel_server.config import settings
from agenttel_server.models.service import service_tier
from agenttel_server.models.slo import format_objective
from agenttel_server.platform.benchmarks import AVAILABILITY_BENCHMARKS, SLO_RULES
from agenttel_server.platform.telemetry.baselines import BASELINE_MIN_HOURS
from agenttel_server.platform.telemetry.sketch_aggregator import AGGREGATE_WINDOW_BUCKETS

MIN_PROPOSAL_SPANS = 50
PROVISIONAL_MAX_CONFIDENCE = 0.6
PROVISIONAL_HOURS = 24.0  # under this much data a proposal is provisional
# How sure a target resting on a sample must be that the sample supports it.
SAMPLE_CONFIDENCE = 0.95
# The lowest availability target an SLO accepts (definition.check_definition).
MIN_AVAILABILITY_TARGET = float(SLO_RULES["availability_target"]["min"])


def span_sample(entry: Mapping[str, object]) -> float:
    """Spans behind the operation's current numbers."""
    count = entry.get("computed_span_count")
    if count is not None:
        return float(count)  # type: ignore[arg-type]
    if settings.slo_streaming_error_rate_enabled:
        return 0.0  # the server's first count is on its way
    return float(entry.get("throughput_rpm", 0) or 0) * AGGREGATE_WINDOW_BUCKETS  # type: ignore[arg-type]


def has_history(entry: Mapping[str, object]) -> bool:
    """True when a baseline exists (server-computed or from the AgentTel SDK)."""
    return entry.get("baseline_error_rate") is not None or entry.get("baseline_latency_p99_ms") is not None


def ready_for_proposal(entry: Mapping[str, object]) -> bool:
    return has_history(entry) or span_sample(entry) >= MIN_PROPOSAL_SPANS


def is_provisional(entry: Mapping[str, object], data_hours: float) -> bool:
    """Under a day of data, and no baseline (server or SDK) to anchor the target on.

    An SDK baseline is history the server's store doesn't hold, so a target
    anchored on it isn't resting on a short sample (its risk still says how
    little of the store's own data backs it).
    """
    return data_hours < PROVISIONAL_HOURS and not has_history(entry)


# Sentences end at . ! or ? followed by space (not at the point in "99.5").
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])(\s+)")
_PROVISIONAL = re.compile(r"provisional|after a day of traffic|under 24 hours of data", re.IGNORECASE)


def strip_provisional(reasoning: str) -> str:
    """The reasoning without sentences saying the target is provisional: the
    ``provisional`` field says that, and only while it is true."""
    parts = _SENTENCE_BREAK.split(reasoning.strip())
    kept: list[str] = []
    for i in range(0, len(parts), 2):  # sentence, then the space after it
        sentence = parts[i]
        if sentence and not _PROVISIONAL.search(sentence):
            kept.extend([sentence, parts[i + 1] if i + 1 < len(parts) else ""])
    return "".join(kept).strip()


def cap_provisional(
    proposals: list[dict[str, object]], provisional: set[tuple[str, str]],
) -> list[dict[str, object]]:
    """Cap confidence for provisional operations; keep the note out of every reasoning.

    Applied to every proposal, whether the LLM or the heuristics wrote it, so the
    rule holds even when a model ignores the prompt.
    """
    capped: list[dict[str, object]] = []
    for proposal in proposals:
        updated = {**proposal, "reasoning": strip_provisional(str(proposal.get("reasoning", "")))}
        if (proposal.get("service"), proposal.get("operation")) in provisional:
            confidence = float(proposal.get("confidence", PROVISIONAL_MAX_CONFIDENCE))  # type: ignore[arg-type]
            updated["confidence"] = min(confidence, PROVISIONAL_MAX_CONFIDENCE)
        capped.append(updated)
    return capped


# --- an availability target that rests on a sample ---------------------------------------------------


def _number(value: object) -> float | None:
    try:
        return None if value is None else float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def availability_sample(entry: Mapping[str, object]) -> tuple[float, float] | None:
    """(requests, failed) behind an operation's availability when it has no baseline error rate, or
    None: with a baseline, or nothing counted. The SLI's so far where the store answered
    (``SloAgent._with_sli_so_far``), else the aggregator window's spans (``span_sample``) at the
    error rate the target would read, so the counts are of the same requests as the rate. Counts are
    span weights: with sampling they are the requests the spans stand for."""
    if entry.get("baseline_error_rate") is not None:
        return None
    requests = _number(entry.get("sli_requests"))
    if requests is not None and requests > 0:
        return requests, min(max(_number(entry.get("sli_errors")) or 0.0, 0.0), requests)
    requests = span_sample(entry)
    if requests <= 0:
        return None
    rate = _number(entry.get("sli_error_rate"))
    rate = rate if rate is not None else _number(entry.get("error_rate")) or 0.0
    return requests, min(max(rate, 0.0), 1.0) * requests


# --- bounds that hold however often a growing sample is read ------------------------------------------
#
# Each is a test martingale's crossing (Ville's inequality): for a rate p, the likelihood of the sample
# under rates q on one side of p, averaged over q uniform on that side, over its likelihood under p.
# Under p its expectation is 1 at every n, so the chance it ever reaches 1 / (1 − confidence) is at most
# 1 − confidence, however many times it's looked at; the bound is the p where it does now.
#
#     upper, q in [0, p]:  M⁺(p) = ∫₀¹ tᵏ ((1 − p·t) / (1 − p))ⁿ⁻ᵏ dt         rising in p
#     lower, q in [p, 1]:  M⁻(p) = ∫₀¹ ((1 − (1 − p)·s) / p)ᵏ sⁿ⁻ᵏ ds         falling in p
#
# In closed form through the incomplete beta function, with k failed of n.


@lru_cache(maxsize=8192)  # a cycle asks for an operation's bound several times
def error_rate_upper_bound(failed: float, requests: float, confidence: float = SAMPLE_CONFIDENCE) -> float:
    """The upper bound on an error rate that ``failed`` of ``requests`` support at ``confidence``, at
    every sample size at once (a confidence sequence): the p where M⁺(p) reaches 1 / (1 − confidence).
    With 0 failures it's about 4.5/n at 95%, where the exact binomial bound for a single look
    (Clopper-Pearson) is about 3/n."""
    if requests <= 0:
        return 1.0
    failed = min(max(failed, 0.0), requests)
    if failed >= requests:
        return 1.0
    crossing = -math.log1p(-confidence)
    low, high = failed / requests, 1.0
    for _ in range(200):
        mid = (low + high) / 2.0
        if mid <= 0.0 or _log_mixture_upper(mid, failed, requests) < crossing:
            low = mid
        else:
            high = mid
        if high - low <= 1e-12 * high:
            break
    return high


@lru_cache(maxsize=8192)
def error_rate_lower_bound(failed: float, requests: float, confidence: float = SAMPLE_CONFIDENCE) -> float:
    """The lower bound to go with ``error_rate_upper_bound``: the p where M⁻(p) reaches 1 / (1 −
    confidence). 0 with no failures."""
    if requests <= 0:
        return 0.0
    failed = min(max(failed, 0.0), requests)
    if failed <= 0:
        return 0.0
    crossing = -math.log1p(-confidence)
    low, high = 0.0, failed / requests
    for _ in range(200):
        mid = (low + high) / 2.0
        if mid >= 1.0 or _log_mixture_lower(mid, failed, requests) < crossing:
            high = mid
        else:
            low = mid
        if high - low <= 1e-12 * high:
            break
    return low


def _log_mixture_upper(p: float, failed: float, requests: float) -> float:
    """log M⁺(p) = log B(k+1, n−k+1) + log I_p(k+1, n−k+1) − (k+1)·log p − (n−k)·log(1−p)."""
    a, b = failed + 1.0, requests - failed + 1.0
    return _log_beta(a, b) + _log_beta_cdf(p, a, b) - a * math.log(p) - (requests - failed) * math.log1p(-p)


def _log_mixture_lower(p: float, failed: float, requests: float) -> float:
    """log M⁻(p) = log B(k+1, n−k+1) + log I_1−p(n−k+1, k+1) − k·log p − (n−k+1)·log(1−p)."""
    a, b = failed + 1.0, requests - failed + 1.0
    return _log_beta(a, b) + _log_beta_cdf(1.0 - p, b, a) - failed * math.log(p) - b * math.log1p(-p)


def _log_beta(a: float, b: float) -> float:
    return math.lgamma(a) + math.lgamma(b) - math.lgamma(a + b)


def _log_beta_cdf(x: float, a: float, b: float) -> float:
    """log I_x(a, b), where I_x itself can be too small for a float."""
    if x <= 0.0:
        return -math.inf
    if x >= 1.0:
        return 0.0
    log_front = math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log1p(-x)
    if x < (a + 1.0) / (a + b + 2.0):
        return log_front + math.log(_beta_fraction(a, b, x) / a)
    return math.log1p(-min(math.exp(log_front) * _beta_fraction(b, a, 1.0 - x) / b, 1.0 - 1e-16))


def tier_floor(tier: str) -> float:
    """The lowest availability that's typical for a tier (the bottom of its benchmark range)."""
    benchmarks = AVAILABILITY_BENCHMARKS.get(service_tier(tier) if tier else "standard", AVAILABILITY_BENCHMARKS["standard"])
    return float(benchmarks["range"]["min"])


def supported_availability(entry: Mapping[str, object]) -> float | None:
    """The highest availability target the operation's sample supports at SAMPLE_CONFIDENCE, on the
    agent's steps and rounded down (``snap_availability_target``: 4 places over 99%, a 0.5-point step
    at or under it, so 1 − U of 98.71% gives 98.5%); None when its target doesn't rest on a sample (a
    baseline) or there's nothing counted."""
    sample = availability_sample(entry)
    if sample is None:
        return None
    requests, failed = sample
    return _supported(failed, requests)


def _supported(failed: float, requests: float) -> float:
    return snap_availability_target(1.0 - error_rate_upper_bound(failed, requests))


def sample_decides(entry: Mapping[str, object]) -> bool:
    """Whether an availability proposal resting on a sample can be made: the sample supports a
    target an SLO accepts, and its bounds say which side of the tier's lowest typical target the
    operation is on, at SAMPLE_CONFIDENCE either way however often the sample has been read. Below
    it, also only once the target is measured to a step (``_measured_to_a_step``). True with a
    baseline (nothing rests on a sample); False with nothing counted."""
    if entry.get("baseline_error_rate") is not None:
        return True
    sample = availability_sample(entry)
    if sample is None:
        return False
    requests, failed = sample
    return _decides(failed, requests, str(entry.get("tier", "standard")))


def _decides(failed: float, requests: float, tier: str) -> bool:
    """``sample_decides`` on counts."""
    supported = 1.0 - error_rate_upper_bound(failed, requests)
    if supported < MIN_AVAILABILITY_TARGET:
        return False
    floor = tier_floor(tier)
    if supported >= floor:
        return True
    return 1.0 - error_rate_lower_bound(failed, requests) < floor and _measured_to_a_step(failed, requests, tier)


# The counts requests_needed tries, from MIN_PROPOSAL_SPANS on, each 1% over the last (a coarser step can pass
# over the first count that decides), up to 2 million: a day at about 1,400 a minute, so past them the day comes
# first for nearly every operation, and the answer is the day. One grid, so any search from any count is the
# same few hundred steps along it, and its answer can be cached.
_NEEDED_LIMIT = 2_000_000
_NEEDED_STEP = 1.01


def _needed_grid() -> tuple[int, ...]:
    grid = [MIN_PROPOSAL_SPANS]
    while grid[-1] < _NEEDED_LIMIT:
        grid.append(math.floor(grid[-1] * _NEEDED_STEP) + 1)
    return tuple(grid[:-1])


_NEEDED_GRID = _needed_grid()


def requests_needed(rate: float, tier: str) -> int | None:
    """About how many requests an operation failing at ``rate`` needs before its sample decides an
    availability target (``sample_decides``), if it goes on failing at that rate: the first count on the grid
    where it would. None when no count of them would (``never_decides`` says why): that operation waits for
    its baseline. Not monotonic in the rate, as the test compares two targets rounded onto 0.5-point steps:
    1% failing decides at about 4,800 requests, 1.2% at about 15,000, 2.99% at about 54,000.

    Up to about half a second the first time for a rate and tier, cached after: callers off the event loop
    (the SLO agent works its waits out in a thread), with the rate rounded (``availability_wait``)."""
    return _first_deciding(rate, tier, 0)


def requests_needed_after(rate: float, tier: str, requests: float) -> int | None:
    """``requests_needed``, counting only past ``requests``: what a sample at that rate that doesn't decide yet,
    its failures rounded otherwise than the grid's, needs."""
    index = bisect_right(_NEEDED_GRID, requests)
    return _first_deciding(rate, tier, index) if index < len(_NEEDED_GRID) else None


@lru_cache(maxsize=4096)
def _first_deciding(rate: float, tier: str, index: int) -> int | None:
    """The first count on the grid from ``_NEEDED_GRID[index]`` on where a sample failing at ``rate`` decides."""
    for requests in _NEEDED_GRID[index:]:
        if _decides(round(rate * requests), float(requests), tier):
            return requests
    return None


def never_decides(rate: float, tier: str) -> str:
    """Why no count decides a target at ``rate`` (``requests_needed`` None), from the 95% bounds at the most
    requests it looks at: "lowest" when even they can't support MIN_AVAILABILITY_TARGET, the lowest
    availability target the agent proposes (failing close to 10%); "floor" when the bounds stay on both sides of
    the tier's lowest typical target (failing about 0.5%, standard tier)."""
    requests = float(_NEEDED_GRID[-1])
    supported = 1.0 - error_rate_upper_bound(round(rate * requests), requests)
    return "lowest" if supported < MIN_AVAILABILITY_TARGET else "floor"


def _about(count: float, above: float = 0.0) -> str:
    """A count said roughly: to the hundred under 10,000 (905 reads "900"), else to 2 significant figures
    (14,638 reads "15,000"); rounded up instead where rounding would say no more than ``above``, the requests
    so far (1,020 needed with 1,000 in reads "1,100", not "1,000")."""
    unit = 100.0 if count < 10_000 else 10.0 ** (math.floor(math.log10(count)) - 1)
    rounded = round(count / unit) * unit
    if rounded <= above:
        rounded = math.floor(above / unit) * unit + unit
    return f"{max(rounded, 100):,.0f}"


def _count_words(count: float) -> str:
    """A count of requests or failures as the SLI holds it: whole, or to a tenth where sampled spans weigh it
    (a span kept 1 in 10 counts as 10), so a fraction of a failure reads as one: "0.4", never "0" beside a
    failure rate over 0%."""
    return f"{count:,.0f}" if abs(count - round(count)) < 0.05 else f"{count:,.1f}"


def _rate_words(rate: float) -> str:
    """A failure rate to 2 significant figures: "2.1%", "0.5%", "0.05%"."""
    return f"{rate * 100:.2g}%"


def availability_wait(entry: Mapping[str, object]) -> dict[str, object] | None:
    """What's recorded of an availability proposal not offered yet because the operation's sample doesn't
    decide a target (``sample_decides``), for the SLO agent's Activity: the requests and failures so far,
    about how many requests it needs at the rate so far (``requests_needed``, None when it waits for its
    baseline), and ``detail``, a sentence or two saying what it waits for. None when nothing rests on a
    sample (a baseline), nothing is counted, or the sample decides.

    Whatever the count, the operation's baseline error rate comes after BASELINE_MIN_HOURS hours with
    requests, and with it a proposal: the words say that too. CPU-bound the first time for a rate
    (``requests_needed``): call it off the event loop."""
    sample = availability_sample(entry)
    if sample is None or sample_decides(entry):
        return None
    requests, failed = sample
    tier = str(entry.get("tier", "standard"))
    floor = format_objective(tier_floor(tier))
    rate = failed / requests
    # To 0.001 points: a cached answer a fraction of a request's rate away is the same answer
    rounded = round(rate, 5)
    needed = requests_needed(rounded, tier)
    if needed is not None and needed <= requests:
        # At that rate a smaller sample would decide, but this one, its failures rounded otherwise, doesn't
        needed = requests_needed_after(rounded, tier, requests)
    day = f"{BASELINE_MIN_HOURS} hours with requests"
    so_far = f"{_rate_words(rate)} of its requests fail so far ({_count_words(failed)} of {_count_words(requests)})"
    if needed is None and never_decides(rounded, tier) == "lowest":
        lowest = format_objective(MIN_AVAILABILITY_TARGET)
        detail = (
            f"{so_far}, too many for its requests to support even {lowest}, the lowest availability target the "
            f"agent proposes. The agent looks again once it has {day} to take a normal error rate from."
        )
    elif needed is None:
        detail = (
            f"{so_far}, too close to {floor} to tell which side it's on. "
            f"The agent proposes once it has {day} to take a normal error rate from."
        )
    elif failed <= 0:
        detail = (
            f"None of its {_count_words(requests)} requests has failed so far. "
            f"The agent proposes once about {_about(needed, requests)} have come in, or once it has {day}."
        )
    elif 1.0 - rate < tier_floor(tier):
        detail = (
            f"{so_far}. That's under {floor}, so the agent sets a target it can keep only once it has "
            f"about {_about(needed, requests)} requests at that rate, or {day} if that comes first."
        )
    else:
        detail = f"{so_far}. The agent proposes once about {_about(needed, requests)} have come in, or once it has {day}."
    return {
        "requests_so_far": round(requests, 2),
        "failed_so_far": round(failed, 2),
        "requests_needed": needed,
        "detail": detail,
    }


def _measured_to_a_step(failed: float, requests: float, tier: str) -> bool:
    """Whether the target the sample's 95% bound gives is no more than one 0.5-point step under the
    target its measured rate gives (both by ``heuristic_availability_target``): the bound is narrow enough
    that the target says what the operation does, not how few requests it has had. 16 failed of 1,000
    (98.4% measured): 93.5% against 96.5%, so not yet; 160 of 10,000, 95.5% against 96.5%, not yet
    either; 1,600 of 100,000, 96.5% both."""
    by_bound = min(
        heuristic_availability_target(error_rate_upper_bound(failed, requests), None, 0.0, tier)[0],
        _supported(failed, requests),
    )
    by_rate = heuristic_availability_target(failed / requests, None, 0.0, tier)[0]
    return by_bound >= by_rate - AVAILABILITY_STEP - 1e-9


def tier_ceiling(entry: Mapping[str, object]) -> float:
    """The highest availability target the agent proposes for the operation's tier: 99.99% critical,
    99.9% standard, 99% background (``heuristic_availability_target``'s ceiling)."""
    return float(get_benchmark_for_tier(str(entry.get("tier", "standard")))["availability_target"])


def sample_fields(entry: Mapping[str, object]) -> dict[str, object]:
    """What the LLM is given of an availability target's sample: requests, failed, and the highest
    target on the agent's steps they support, held to the tier's ceiling as the agent's own target is.
    Nothing with a baseline."""
    sample = availability_sample(entry)
    if sample is None:
        return {}
    requests, failed = sample
    return {"sample": {
        "requests": round(requests, 2), "failed": round(failed, 2),
        "max_availability": min(_supported(failed, requests), tier_ceiling(entry)),
    }}


def sample_words(entry: Mapping[str, object]) -> str:
    """The sample an availability target rests on, for a reasoning: "0 failed of 182 requests". Empty
    with none."""
    sample = availability_sample(entry)
    if sample is None:
        return ""
    requests, failed = sample
    return f"{failed:,.0f} failed of {requests:,.0f} requests"


def cap_to_sample(
    proposals: list[dict[str, object]], entries: Mapping[tuple[object, object], Mapping[str, object]],
) -> list[dict[str, object]]:
    """Availability targets no higher than the operation's sample supports (``supported_availability``),
    whoever wrote them: applied to every proposal, as ``cap_provisional`` is, so it holds when a model
    ignores the prompt. A lowered one is on the agent's steps, and says so and from what; its headroom
    is from the baseline it states, and an industry comparison about the old target goes. A target
    over 1 isn't one: it stays, for Accept to refuse. One at or under the cap is the LLM's own, as it
    wrote it. The agent has already given the heuristics' proposal in place of an LLM's that can't
    stand this way (``stands_on_the_steps``), among them one over a tier's ceiling that is at or under
    what the sample supports, so the cap a lowered one names is the most its sample supports, and under
    its tier's ceiling."""
    capped: list[dict[str, object]] = []
    for proposal in proposals:
        entry = entries.get((proposal.get("service"), proposal.get("operation")))
        target = _number(proposal.get("target"))
        cap = supported_availability(entry) if entry is not None and str(proposal.get("type", "")).lower() == "availability" else None
        if cap is None or target is None or target > 1.0 or target <= cap:
            capped.append(proposal)
            continue
        kept = {key: value for key, value in proposal.items() if key != "industry_comparison"}
        baseline = _number(proposal.get("baseline")) or 0.0
        reasoning = (
            f"{str(proposal.get('reasoning', '')).strip()} Lowered from {format_objective(target)} to "
            f"{format_objective(cap)}, the most that {sample_words(entry)} support "
            f"at {SAMPLE_CONFIDENCE:.0%} confidence."
        ).strip()
        capped.append({
            **kept, "target": cap, "reasoning": reasoning,
            **({"headroom_pct": round((baseline - cap) / baseline * 100, 1)} if baseline > 0 else {}),
        })
    return capped


def stands_on_the_steps(proposal: Mapping[str, object], entry: Mapping[str, object]) -> bool:
    """Whether an availability proposal's target can stand for an operation whose target rests on a
    sample, with words that are true: on the agent's steps as its card shows it (``on_the_steps``) and
    at most what the sample supports and the tier's ceiling, the LLM's own as it wrote it; or over what
    the sample supports, where that is under the ceiling and the most the sample supports to 0.01
    points, for ``cap_to_sample`` to lower it to and say so. Not 98.71% under a cap of 99.88%, which is
    off the steps, nor 99% over 96 failed of 10,000 requests: they support 98.71%, and the step under
    it, 98.5%, isn't the most. Nor 99.9% on a background-tier sample that supports 99.35%: the tier's
    99% ceiling, not the sample, is what holds that target, so "the most that … support" would be
    untrue of it. True with a baseline, and for what isn't a target (none, or over 1, for Accept to
    refuse)."""
    sample = availability_sample(entry)
    target = _number(proposal.get("target"))
    if sample is None or target is None or target > 1.0:
        return True
    requests, failed = sample
    cap = _supported(failed, requests)
    ceiling = tier_ceiling(entry)
    if target > ceiling and ceiling <= cap:
        return False  # the ceiling holds it: the heuristics' proposal says so
    if target <= cap:
        return on_the_steps(target)
    return 1.0 - error_rate_upper_bound(failed, requests) - cap < 1 / 10_000


# --- an availability target that rests on a baseline ---------------------------------------------------


def baseline_bound(entry: Mapping[str, object]) -> float | None:
    """The highest availability target the agent gives an operation with a baseline error rate (the
    SDK's, or the SLI's own after a day of readings), a model's too: the agent's own target, the highest
    on its steps that leaves at least half the error budget at that rate, at most the tier's ceiling
    (``half_budget_target``). So a model's target never leaves less than half the budget at the normal
    rate, as the agent's own doesn't. None with no baseline error rate: a target resting on a sample has
    the sample's rules (``stands_on_the_steps``, ``cap_to_sample``)."""
    normal_error = _number(entry.get("baseline_error_rate"))
    if normal_error is None:
        return None
    return half_budget_target(normal_error, str(entry.get("tier", "standard")))


def held_to_the_baseline(proposal: Mapping[str, object], entry: Mapping[str, object]) -> dict[str, object] | None:
    """An LLM's availability proposal no higher than ``baseline_bound``. One at or under it, to 4 places
    as its card shows it, is the LLM's own as it wrote it, as is one with no baseline (the sample's rules
    hold it) or what isn't a target (none, or over 1, for Accept to refuse). One over it is lowered to it:
    its reasoning is the LLM's less each sentence about the target it no longer proposes
    (``without_sentences_about``), its headroom is from the normal availability, and an industry
    comparison, about the old target, goes. None where every sentence is about that target: nothing of
    the LLM's words would be left, and the heuristics' proposal, in their words, takes its place
    (``SloAgent._on_the_steps``)."""
    bound = baseline_bound(entry)
    target = _number(proposal.get("target"))
    if bound is None or target is None or target > 1.0 or round(target, 4) <= bound:
        return dict(proposal)
    reasoning = without_sentences_about(str(proposal.get("reasoning", "")), target)
    if not reasoning:
        return None
    normal = 1.0 - float(entry["baseline_error_rate"])  # type: ignore[arg-type]
    kept = {key: value for key, value in proposal.items() if key != "industry_comparison"}
    return {
        **kept, "target": bound, "reasoning": reasoning,
        **({"headroom_pct": round((normal - bound) / normal * 100, 1)} if normal > 0 else {}),
    }


# A number in a reasoning: "99.95" of "99.95%", "0.9995", "21.6" of "21.6 minutes".
_NUMBER = re.compile(r"\d+(?:\.\d+)?")
# A length of time, as a downtime is given: "21.6 minutes", "4.4 hours", "21m 36s".
_DURATION = re.compile(r"\d\s?(?:s|secs?|seconds?|m|mins?|minutes?|h|hrs?|hours?)\b", re.IGNORECASE)
# Words that make a figure in the same sentence one about a target: a budget, a downtime, a headroom.
_ROOM = re.compile(r"budget|downtime|headroom", re.IGNORECASE)
# Nines: "three nines", "an extra nine".
_NINES = re.compile(r"\bnines?\b", re.IGNORECASE)


def without_sentences_about(reasoning: str, target: float) -> str:
    """The reasoning without each sentence that says what holds only of ``target``: one stating it or its
    error budget (1 − target), as written or to the 4 places its card would show, as a percentage (99.95%,
    0.05%), a fraction (0.9995) or a bare percentage (99.95); one giving a figure for a budget, a downtime
    or a headroom, or a length of time, as a downtime is given ("Error budget: 21.6 minutes/month"); and
    one counting nines. Any of them would be untrue of a lower target."""
    shown = round(target, 4)
    figures = (target, shown, 1.0 - target, 1.0 - shown)

    def about_it(sentence: str) -> bool:
        numbers = [float(digits) for digits in _NUMBER.findall(sentence)]
        return (
            any(abs(read - figure) < 1e-9 for number in numbers for read in (number, number / 100) for figure in figures)
            or (bool(numbers) and _ROOM.search(sentence) is not None)
            or _DURATION.search(sentence) is not None
            or _NINES.search(sentence) is not None
        )

    parts = _SENTENCE_BREAK.split(reasoning.strip())
    kept: list[str] = []
    for i in range(0, len(parts), 2):  # sentence, then the space after it
        sentence = parts[i]
        if sentence and not about_it(sentence):
            kept.extend([sentence, parts[i + 1] if i + 1 < len(parts) else ""])
    return "".join(kept).strip()


def bound_words(entry: Mapping[str, object]) -> str:
    """What the sample says of the error rate, for a reasoning: "0 failed of 182 requests: at 95%
    confidence the error rate is at most 1.64%". The rate is rounded up, so "at most" stays true. Empty
    with no sample."""
    sample = availability_sample(entry)
    if sample is None:
        return ""
    requests, failed = sample
    bound = math.ceil(round(error_rate_upper_bound(failed, requests) * 10_000, 6)) / 100
    return (
        f"{sample_words(entry)}: at {SAMPLE_CONFIDENCE:.0%} confidence the error rate is at most {bound:.2f}%"
    )


def _beta_fraction(a: float, b: float, x: float) -> float:
    """The continued fraction for I_x(a, b), by the modified Lentz method."""
    tiny, eps = 1e-300, 1e-15
    c, d = 1.0, 1.0 - (a + b) * x / (a + 1.0)
    d = 1.0 / (d if abs(d) > tiny else tiny)
    h = d
    for m in range(1, 100_000):
        for numerator in (
            m * (b - m) * x / ((a - 1.0 + 2 * m) * (a + 2 * m)),
            -(a + m) * (a + b + m) * x / ((a + 2 * m) * (a + 1.0 + 2 * m)),
        ):
            d = 1.0 + numerator * d
            d = 1.0 / (d if abs(d) > tiny else tiny)
            c = 1.0 + numerator / c
            c = c if abs(c) > tiny else tiny
            h *= d * c
        if abs(d * c - 1.0) < eps:
            break
    return h
