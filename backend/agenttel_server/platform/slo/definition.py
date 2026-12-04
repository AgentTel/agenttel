"""What an SLO counts as bad, and what it may be set to.

    SLI bucket ─▶ sli_counts(slo, bucket) ─▶ Counts(total, bad) ─▶ windows.py
    raw span   ─▶ bad_spans(slo)          ─▶ the same rule for one span: the drill-down's list

The one place a kind of SLO says which of its requests are bad. Availability: the failed ones.
Latency: those over the threshold, by the store's histogram (``SliBucket.latency``, read with
``with_latency=True``; ``needs_latency`` says when). Everything after that is the same maths
for every kind. A drill-down into a chart's bars lists their bad spans by ``bad_spans``, and
groups them by ``drill_defaults`` and ``slow_bands``, so it never asks what kind it has.

``check_definition`` holds the ranges (``SLO_RULES``) that POST, PATCH, a proposal's accept and
the agents' actions all use. A row saved before a rule existed stays measured.

Every function here ends with a raise on a kind it doesn't know, so adding a kind fails loudly
until each has its branch.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass

from agenttel_server.models.drill import DrillGroup
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.models.telemetry_store import SliBucket, SliRank, SpanOrder, SpanRecord
from agenttel_server.platform.benchmarks import SLO_RULES
from agenttel_server.platform.slo.windows import Counts
from agenttel_server.platform.telemetry_store.histogram import (
    bucket_index,
    bucket_upper,
    weight_above,
)


class SloDefinitionError(ValueError):
    """An SLO's definition is out of range; its message is one sentence for a person."""


def _latency_threshold(slo: SloDefinition) -> float | None:
    """The threshold a latency SLO measures against, or None when it can't be measured: a row saved
    on a whole service, or a saved target that isn't a positive number."""
    if slo.unmeasurable_reason or not math.isfinite(slo.target) or slo.target <= 0:
        return None
    return slo.target


def sli_counts(slo: SloDefinition, bucket: SliBucket) -> Counts:
    """A bucket's requests and the bad ones among them, for this SLO.

    A latency bucket with requests and no histogram raises: it was read without
    ``with_latency``, and would otherwise read as nothing slow. A saved threshold that can't be
    measured against reads as no data, so that row blocks no other SLO in the batch.
    """
    if slo.slo_type == SloType.AVAILABILITY:
        return Counts(bucket.total, bucket.errors)
    if slo.slo_type == SloType.LATENCY:
        threshold = _latency_threshold(slo)
        if threshold is None:
            return Counts(0.0, 0.0)
        if bucket.latency is None and bucket.total > 0:
            raise RuntimeError(f"SLO {slo.id} is a latency SLO, read without with_latency")
        return Counts(bucket.total, weight_above(bucket.latency or {}, threshold))
    raise ValueError(f"Unknown SLO type: {slo.slo_type}")


@dataclass(frozen=True)
class BadSpans:
    """Which raw spans an SLO counts as bad: ``sli_counts``' rule for buckets, for one span.

    Availability: the failed ones. Latency: those in a histogram bucket above ``over_bucket``, the
    one holding the threshold, so a 300 ms SLO's slow spans are slower than 304.437 ms, as its bars
    count them. Which of a key's spans count at all is the read's ``sli_set``, not this.
    ``threshold_ms`` is the threshold itself, the number its user set, for whatever asks by that number
    rather than counts (Open in Traces' slow tab); the bucket is read from it, so the two always agree.
    """

    errors_only: bool = False
    threshold_ms: float | None = None  # the latency SLO's threshold as it was set: 300 for 300 ms

    @property
    def over_bucket(self) -> int | None:
        """The histogram bucket holding the threshold: a bucket above this one is slow. None: no threshold."""
        return None if self.threshold_ms is None else bucket_index(self.threshold_ms)

    @property
    def slow_over_ms(self) -> float | None:
        """What a slow span is slower than: the top of the threshold's bucket, 304.437 for 300 ms."""
        return None if self.over_bucket is None else bucket_upper(self.over_bucket)

    def is_bad(self, span: SpanRecord) -> bool:
        """Whether a span the SLI counts is one of its bad ones."""
        if self.errors_only and not span.is_error:
            return False
        return self.over_bucket is None or bucket_index(span.duration_ms) > self.over_bucket


def bad_spans(slo: SloDefinition) -> BadSpans | None:
    """Which raw spans this SLO counts as bad, or None for a latency SLO that can't be measured,
    which ``sli_counts`` counts nothing bad in."""
    if slo.slo_type == SloType.AVAILABILITY:
        return BadSpans(errors_only=True)
    if slo.slo_type == SloType.LATENCY:
        threshold = _latency_threshold(slo)
        return None if threshold is None else BadSpans(threshold_ms=threshold)
    raise ValueError(f"Unknown SLO type: {slo.slo_type}")


@dataclass(frozen=True)
class DrillDefaults:
    """How a drill-down opens on an SLO's bad requests: what it groups them by, which it lists first,
    and how a read split by operation ranks the SLO's operations."""

    group: DrillGroup
    order: SpanOrder
    rank: SliRank


def drill_defaults(slo: SloDefinition) -> DrillDefaults:
    """An availability SLO's failures newest first, by status code on an operation and by operation on a
    whole service; a latency SLO's slow requests slowest first, by how slow."""
    if slo.slo_type == SloType.AVAILABILITY:
        # A saved "" is the whole service, as slo_key reads it.
        group: DrillGroup = "status" if slo.operation_name else "operation"
        return DrillDefaults(group=group, order=SpanOrder.NEWEST, rank=SliRank(by="errors"))
    if slo.slo_type == SloType.LATENCY:
        bad = bad_spans(slo)
        rank = SliRank(by="total") if bad is None else SliRank(by="slow", over_bucket=bad.over_bucket)
        return DrillDefaults(group="duration", order=SpanOrder.SLOWEST, rank=rank)
    raise ValueError(f"Unknown SLO type: {slo.slo_type}")


@dataclass(frozen=True)
class SlowBand:
    """A latency SLO's slow requests in one band of durations. ``bad`` is the weight in the histogram
    buckets above ``from_ms`` and up to ``to_ms`` (None: no top), edges a bucket holds, as the bar counts
    slow; ``label_from_ms`` and ``label_to_ms`` are the round values those edges stand for."""

    label_from_ms: float
    label_to_ms: float | None
    from_ms: float
    to_ms: float | None
    bad: float


SLOW_BAND_EDGES = 3  # the threshold and two above it, then "over"


def _round_ms_from(least: float) -> float:
    """The smallest of …, 0.1, 0.3, 1, 3, 10, 30, … ms that is at least ``least``."""
    exponent = math.floor(math.log10(least)) - 1  # one lower, in case log10 rounded up
    while True:
        for mantissa in (1, 3):
            # Dividing by an exact power of ten keeps 0.3 at 0.3, where 3 * 0.1 isn't.
            value = mantissa * 10.0**exponent if exponent >= 0 else mantissa / 10.0**-exponent
            if value >= least:
                return value
        exponent += 1


def slow_bands(slo: SloDefinition, latency: Mapping[int, float]) -> list[SlowBand]:
    """A latency SLO's slow requests in a histogram, by how slow: from the threshold to the next round
    value (1-3-10) at least twice it, from there to the next, and over that. 300 ms gives 300 ms to 1 s,
    1 s to 3 s and over 3 s. Every edge is cut at the top of its histogram bucket, as the threshold is,
    so the bands add up to the slow weight ``sli_counts`` counts. A band with no weight in it is still
    there. Availability has none, nor does a latency SLO that can't be measured."""
    if slo.slo_type == SloType.AVAILABILITY:
        return []
    if slo.slo_type == SloType.LATENCY:
        threshold = _latency_threshold(slo)
        if threshold is None:
            return []
        labels: list[float] = [threshold]
        while len(labels) < SLOW_BAND_EDGES:
            labels.append(_round_ms_from(2 * labels[-1]))
        edges = [(label, bucket_index(label)) for label in labels]
        bands = []
        for i, (label_from, low) in enumerate(edges):
            label_to, high = edges[i + 1] if i + 1 < len(edges) else (None, None)
            bad = sum((w for b, w in latency.items() if b > low and (high is None or b <= high)), 0.0)
            bands.append(SlowBand(
                label_from_ms=label_from, label_to_ms=label_to,
                from_ms=bucket_upper(low), to_ms=None if high is None else bucket_upper(high), bad=bad,
            ))
        return bands
    raise ValueError(f"Unknown SLO type: {slo.slo_type}")


def availability_on(service_name: str, operation_name: str | None) -> SloDefinition:
    """The availability SLO an operation would have, to count its requests before it has one: which
    of them are bad doesn't depend on the target."""
    return SloDefinition(
        id=f"availability/{service_name}/{operation_name or ''}", name=f"{operation_name or service_name} availability",
        service_name=service_name, operation_name=operation_name, slo_type=SloType.AVAILABILITY, target=0.99,
    )


def _reads_latency(slo_type: SloType) -> bool:
    if slo_type == SloType.AVAILABILITY:
        return False
    if slo_type == SloType.LATENCY:
        return True
    raise ValueError(f"Unknown SLO type: {slo_type}")


def needs_latency(slos: Iterable[SloDefinition]) -> bool:
    """Whether a store read for these SLOs has to ask for histograms."""
    return any(_reads_latency(slo.slo_type) for slo in slos)


def check_window(window_days: int) -> None:
    """Raises unless ``window_days`` is a window an SLO can have."""
    allowed = SLO_RULES["window_days"]
    if window_days not in allowed:
        raise SloDefinitionError(f"window_days must be one of: {', '.join(str(days) for days in allowed)}")


def check_definition(
    slo_type: SloType,
    target: float,
    objective: float | None = None,
    window_days: int | None = None,
    *,
    new: bool = False,
    operation_name: str | None = None,
) -> None:
    """Raises ``SloDefinitionError`` unless this is a definition an SLO can be given. None for
    ``objective`` or ``window_days`` means it isn't being set. ``new`` is for an SLO being
    created, which a latency SLO has to do on an operation (``operation_name``).
    """
    if not math.isfinite(target):
        raise SloDefinitionError("The target must be a finite number")
    if window_days is not None:
        check_window(window_days)
    if slo_type == SloType.AVAILABILITY:
        allowed = SLO_RULES["availability_target"]
        if not allowed["min"] <= target <= allowed["max"]:
            raise SloDefinitionError(
                f"An availability target is a fraction from {allowed['min']} to {allowed['max']}, such as 0.999",
            )
        if objective is not None:
            raise SloDefinitionError("An availability SLO's target is its objective: set the target alone")
        return
    if slo_type == SloType.LATENCY:
        least = SLO_RULES["latency_threshold_min_ms"]
        if target < least:
            raise SloDefinitionError(f"A latency target is a number of milliseconds of at least {least}, such as 250")
        allowed = SLO_RULES["latency_objective"]
        if objective is not None and not allowed["min"] <= objective <= allowed["max"]:
            raise SloDefinitionError(
                f"A latency objective is a fraction from {allowed['min']} to {allowed['max']}, such as 0.99",
            )
        if new and not (operation_name or "").strip():
            raise SloDefinitionError("A new latency SLO needs an operation: a service-wide one can't be measured right")
        return
    raise SloDefinitionError(f"Unknown SLO type: {slo_type}")


# What refuses an edit of a latency SLO saved on a whole service: it can't be given an operation,
# because that would be a different series. A person removes it and makes one.
NEEDS_OPERATION_MESSAGE = "This SLO covers a whole service, so it can't be measured. Remove it, and create one on an operation."


def check_editable(slo: SloDefinition) -> None:
    """Raises ``SloDefinitionError`` for a saved SLO that can't be edited into something measurable."""
    if slo.unmeasurable_reason:
        raise SloDefinitionError(NEEDS_OPERATION_MESSAGE)


def with_definition(
    slo: SloDefinition, target: float | None = None, objective: float | None = None,
) -> SloDefinition:
    """A copy of the SLO with a new target or objective, each written to the field that holds it
    for this kind. None keeps what's there. Availability's objective is its target, so giving it
    two different ones raises."""
    update: dict[str, float] = {} if target is None else {"target": target}
    if slo.slo_type == SloType.AVAILABILITY:
        if objective is not None:
            if target is not None and target != objective:
                raise ValueError("An availability SLO's target is its objective")
            update["target"] = objective
    elif slo.slo_type == SloType.LATENCY:
        if objective is not None:
            update["latency_objective"] = objective
    else:
        raise ValueError(f"Unknown SLO type: {slo.slo_type}")
    return slo.model_copy(update=update)
