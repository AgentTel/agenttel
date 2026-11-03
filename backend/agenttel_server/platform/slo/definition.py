"""What an SLO counts as bad, and what it may be set to.

    SLI bucket ─▶ sli_counts(slo, bucket) ─▶ Counts(total, bad) ─▶ windows.py

The one place a kind of SLO says which of its requests are bad. Availability: the failed ones.
Latency: those over the threshold, by the store's histogram (``SliBucket.latency``, read with
``with_latency=True``; ``needs_latency`` says when). Everything after that is the same maths
for every kind.

``check_definition`` holds the ranges (``SLO_RULES``) that POST, PATCH, a proposal's accept and
the agents' actions all use. A row saved before a rule existed stays measured.

Every function here ends with a raise on a kind it doesn't know, so adding a kind fails loudly
until each has its branch.
"""

from __future__ import annotations

import math
from collections.abc import Iterable

from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.models.telemetry_store import SliBucket
from agenttel_server.platform.benchmarks import SLO_RULES
from agenttel_server.platform.slo.windows import Counts
from agenttel_server.platform.telemetry_store.histogram import weight_above


class SloDefinitionError(ValueError):
    """An SLO's definition is out of range; its message is one sentence for a person."""


def sli_counts(slo: SloDefinition, bucket: SliBucket) -> Counts:
    """A bucket's requests and the bad ones among them, for this SLO.

    A latency bucket with requests and no histogram raises: it was read without
    ``with_latency``, and would otherwise read as nothing slow. A saved threshold that can't be
    measured against reads as no data, so that row blocks no other SLO in the batch.
    """
    if slo.slo_type == SloType.AVAILABILITY:
        return Counts(bucket.total, bucket.errors)
    if slo.slo_type == SloType.LATENCY:
        if slo.unmeasurable_reason:
            return Counts(0.0, 0.0)
        if bucket.latency is None and bucket.total > 0:
            raise RuntimeError(f"SLO {slo.id} is a latency SLO, read without with_latency")
        if not math.isfinite(slo.target) or slo.target <= 0:
            return Counts(0.0, 0.0)
        return Counts(bucket.total, weight_above(bucket.latency or {}, slo.target))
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
    created, which a latency SLO has to do on an operation (``operation_name``): rollups sum
    every span kind, so a service-wide share of slow requests would be wrong.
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
