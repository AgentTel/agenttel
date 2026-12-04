"""Which raw spans an SLO counts as bad, and how a drill-down groups them: ``bad_spans``,
``drill_defaults`` and ``slow_bands`` in platform/slo/definition.py, beside ``sli_counts``.

    a chart's bar ─▶ sli_counts(slo, bucket).bad
    its spans     ─▶ bad_spans(slo).is_bad(span)    weigh the same
                  ─▶ slow_bands(slo, histogram)     add up to it

A latency SLO's bar counts a request as slow from the histogram bucket above the one holding the
threshold, so the list does too: a 300 ms SLO lists requests slower than 304.437 ms, not 300. Every
kind's own identity runs in test_slo_definition_conformance.py.
"""

from __future__ import annotations

import math
import random
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.models.telemetry_store import SliBucket, SliRank, SpanOrder, SpanRecord
from agenttel_server.platform.slo.definition import (
    BadSpans,
    DrillDefaults,
    bad_spans,
    drill_defaults,
    sli_counts,
    slow_bands,
)
from agenttel_server.platform.slo.windows import Counts
from agenttel_server.platform.telemetry_store import histogram
from agenttel_server.platform.telemetry_store.histogram import bucket_index, bucket_upper

NOW = datetime(2026, 11, 12, 14, 30, tzinfo=timezone.utc)
SERVICE, OPERATION = "checkout", "POST /payments"
TOP_OF_300 = 304.4370214406966  # the top of the histogram bucket holding 300 ms


def _slo(slo_type: SloType, target: float, operation: str | None = OPERATION) -> SloDefinition:
    return SloDefinition(id="s", name="n", service_name=SERVICE, operation_name=operation, slo_type=slo_type, target=target)


def _span(duration_ms: float, *, error: bool = False, weight: float = 1.0) -> SpanRecord:
    return SpanRecord(
        trace_id="t", span_id="s", service_name=SERVICE, operation_name=OPERATION,
        start_time=NOW - timedelta(milliseconds=duration_ms), end_time=NOW, duration_ms=duration_ms,
        status_code=2 if error else 1, is_error=error, sample_weight=weight,
    )


def _bucket(spans: list[SpanRecord]) -> SliBucket:
    """The bucket a store's rollup holds for these spans."""
    latency: dict[int, float] = {}
    for span in spans:
        histogram.add(latency, span.duration_ms, span.sample_weight)
    return SliBucket(
        start=NOW, total=sum(span.sample_weight for span in spans),
        errors=sum(span.sample_weight for span in spans if span.is_error), latency_p99_ms=None, latency=latency,
    )


# --- bad_spans ---------------------------------------------------------------------------------------


def test_a_300_ms_slo_lists_requests_slower_than_its_thresholds_bucket():
    slo = _slo(SloType.LATENCY, 300.0)
    bad = bad_spans(slo)
    assert bad == BadSpans(threshold_ms=300.0)
    assert bad.over_bucket == bucket_index(300.0)
    assert bad.slow_over_ms == TOP_OF_300
    assert round(bad.slow_over_ms, 3) == 304.437

    on_time = [10.0, 299.0, 300.0, 304.0, TOP_OF_300]
    slow = [TOP_OF_300 * (1 + 1e-12), 304.44, 305.0, 1000.0, 60_000.0]
    assert [bad.is_bad(_span(d)) for d in on_time] == [False] * len(on_time)
    assert [bad.is_bad(_span(d)) for d in slow] == [True] * len(slow)
    # The bar counts them the same way.
    assert sli_counts(slo, _bucket([_span(d) for d in on_time + slow])) == Counts(10.0, 5.0)


def test_a_failure_neither_makes_a_fast_request_slow_nor_a_slow_one_less_so():
    bad = bad_spans(_slo(SloType.LATENCY, 300.0))
    assert not bad.is_bad(_span(10.0, error=True))
    assert bad.is_bad(_span(305.0, error=True))


def test_an_availability_slos_bad_spans_are_its_failed_ones_however_long():
    bad = bad_spans(_slo(SloType.AVAILABILITY, 0.99))
    assert bad == BadSpans(errors_only=True)
    assert bad.slow_over_ms is None
    assert bad.is_bad(_span(0.0, error=True))
    assert bad.is_bad(_span(60_000.0, error=True))
    assert not bad.is_bad(_span(60_000.0))
    spans = [_span(5.0, error=True, weight=2.5), _span(5.0), _span(900.0, error=True), _span(900.0, weight=4.0)]
    assert sli_counts(_slo(SloType.AVAILABILITY, 0.99), _bucket(spans)) == Counts(8.5, 3.5)


@pytest.mark.parametrize("slo", [
    _slo(SloType.LATENCY, 300.0, operation=None),
    _slo(SloType.LATENCY, 300.0, operation=""),
    _slo(SloType.LATENCY, 300.0, operation="  "),
    _slo(SloType.LATENCY, float("nan")),
    _slo(SloType.LATENCY, float("inf")),
    _slo(SloType.LATENCY, 0.0),
    _slo(SloType.LATENCY, -5.0),
], ids=["whole-service", "saved-empty", "blank", "nan", "inf", "zero", "negative"])
def test_a_latency_slo_that_cant_be_measured_has_no_bad_spans_and_no_bands(slo):
    assert bad_spans(slo) is None
    assert slow_bands(slo, {bucket_index(10_000.0): 5.0}) == []
    # As its bars count nothing.
    assert sli_counts(slo, _bucket([_span(10_000.0)])) == Counts(0.0, 0.0)


# --- drill_defaults ----------------------------------------------------------------------------------


@pytest.mark.parametrize(("slo", "group", "order", "rank"), [
    (_slo(SloType.AVAILABILITY, 0.99), "status", SpanOrder.NEWEST, SliRank(by="errors")),
    (_slo(SloType.AVAILABILITY, 0.99, operation=None), "operation", SpanOrder.NEWEST, SliRank(by="errors")),
    (_slo(SloType.AVAILABILITY, 0.99, operation=""), "operation", SpanOrder.NEWEST, SliRank(by="errors")),
    (_slo(SloType.LATENCY, 300.0), "duration", SpanOrder.SLOWEST, SliRank(by="slow", over_bucket=bucket_index(300.0))),
    (_slo(SloType.LATENCY, 300.0, operation=None), "duration", SpanOrder.SLOWEST, SliRank(by="total")),
], ids=["availability-operation", "availability-service", "availability-saved-empty", "latency", "latency-unmeasurable"])
def test_a_drill_down_opens_by_the_kind_and_its_key(slo, group, order, rank):
    assert drill_defaults(slo) == DrillDefaults(group=group, order=order, rank=rank)


def test_a_slow_rank_names_its_bucket_and_no_other_rank_does():
    assert SliRank(by="slow", over_bucket=263).over_bucket == 263
    with pytest.raises(ValidationError):
        SliRank(by="slow")
    with pytest.raises(ValidationError):
        SliRank(by="errors", over_bucket=263)


# --- slow_bands --------------------------------------------------------------------------------------


@pytest.mark.parametrize(("threshold", "labels"), [
    (300.0, [300.0, 1000.0, 3000.0]),
    (250.0, [250.0, 1000.0, 3000.0]),
    (1000.0, [1000.0, 3000.0, 10_000.0]),
    (150.0, [150.0, 300.0, 1000.0]),  # twice the threshold is a round value itself
    (0.33, [0.33, 1.0, 3.0]),
    (0.001, [0.001, 0.003, 0.01]),  # the smallest threshold: the zero bucket's top
    (60_000.0, [60_000.0, 300_000.0, 1_000_000.0]),
])
def test_bands_run_from_the_threshold_through_round_values_at_least_twice_the_last(threshold, labels):
    slo = _slo(SloType.LATENCY, threshold)
    bands = slow_bands(slo, {})
    assert [(band.label_from_ms, band.label_to_ms) for band in bands] == list(zip(labels, [*labels[1:], None], strict=True))
    assert [band.from_ms for band in bands] == [bucket_upper(bucket_index(label)) for label in labels]
    assert [band.to_ms for band in bands] == [*(band.from_ms for band in bands[1:]), None]
    assert bands[0].from_ms == bad_spans(slo).slow_over_ms
    assert [band.bad for band in bands] == [0.0, 0.0, 0.0]  # an empty band is still there


def test_a_300_ms_slos_bands_are_cut_at_the_top_of_each_edges_bucket():
    bands = slow_bands(_slo(SloType.LATENCY, 300.0), {})
    assert [round(band.from_ms, 3) for band in bands] == [304.437, 1002.058, 3024.540]
    assert bands[-1].to_ms is None

    # Each duration with its own power-of-two weight, so a band's weight says which spans it holds.
    durations = {10.0: None, 300.0: None, TOP_OF_300: None, 305.0: 0, 1000.0: 0, 1002.0: 0, 1003.0: 1,
                 3000.0: 1, 3024.0: 1, 3025.0: 2, 60_000.0: 2}
    spans = [_span(d, weight=2.0**i) for i, d in enumerate(durations)]
    bucket = _bucket(spans)
    bands = slow_bands(_slo(SloType.LATENCY, 300.0), bucket.latency)
    expected = [sum(2.0**i for i, band in enumerate(durations.values()) if band == which) for which in range(3)]
    assert [band.bad for band in bands] == expected
    assert sum(band.bad for band in bands) == sli_counts(_slo(SloType.LATENCY, 300.0), bucket).bad


@pytest.mark.parametrize("seed", [1, 2, 3])
@pytest.mark.parametrize("threshold", [0.33, 250.0, 256.0, 300.0])
def test_bands_add_up_to_the_slow_count(seed, threshold):
    rng = random.Random(seed)
    spans = [
        _span(rng.lognormvariate(math.log(threshold), 1.5), weight=rng.choice([1.0, 0.1, 2.5, 10.0 / 3.0]))
        for _ in range(3000)
    ]
    slo = _slo(SloType.LATENCY, threshold)
    bucket = _bucket(spans)
    bands = slow_bands(slo, bucket.latency)

    assert all(band.bad > 0 for band in bands)
    assert sum(band.bad for band in bands) == pytest.approx(sli_counts(slo, bucket).bad)
    for band in bands:  # each span in the band its duration says
        top = math.inf if band.to_ms is None else band.to_ms
        held = sum(span.sample_weight for span in spans if band.from_ms < span.duration_ms <= top)
        assert band.bad == pytest.approx(held)


def test_an_availability_slo_has_no_bands():
    assert slow_bands(_slo(SloType.AVAILABILITY, 0.99), {bucket_index(10_000.0): 5.0}) == []
