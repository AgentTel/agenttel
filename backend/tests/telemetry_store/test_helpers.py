"""The helpers every telemetry store shares: the series time rule, the latency histogram, attribute read-back."""

from __future__ import annotations

import math
import random
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.models.telemetry_store import OperationKey, SpanCount, SpanGroupBy
from agenttel_server.platform.telemetry_store import histogram
from agenttel_server.platform.telemetry_store.attributes import read_back, read_back_all
from agenttel_server.platform.telemetry_store.base import lookup_window
from agenttel_server.platform.telemetry_store.series import (
    ENTRY_LOOKBACK,
    HOUR,
    MINUTE,
    entry_cutoff,
    floor_to,
    keys_with_entries,
    plan_series,
    plan_window,
)
from agenttel_server.platform.telemetry_store.traces import span_count, status_codes, status_key
from tests.telemetry_store.status_cases import STATUS_CASES, codes

NOW = datetime(2026, 10, 21, 12, 0, 30, tzinfo=timezone.utc)


# --- the series time rule -----------------------------------------------------------


def test_a_window_starts_no_earlier_than_the_store_floored_to_its_bucket():
    """Nothing exists before the store's start, so the bucket it falls in is complete."""
    started = NOW - timedelta(hours=5, minutes=20)
    month = plan_window(NOW - timedelta(days=30), NOW, now=NOW, store_start=started)
    assert (month.start, month.resolution) == (floor_to(started, HOUR), HOUR)
    hour = plan_window(NOW - timedelta(hours=1), NOW, now=NOW, store_start=started)
    assert hour.start == floor_to(NOW - timedelta(hours=1), MINUTE)  # the store is older than the window


def test_a_short_minute_retention_moves_older_ranges_to_hours():
    three_days = timedelta(days=3)
    assert plan_window(NOW - timedelta(days=5), NOW, now=NOW).resolution == MINUTE
    assert plan_window(NOW - timedelta(days=5), NOW, now=NOW, minute_horizon=three_days).resolution == HOUR
    assert plan_series(NOW - timedelta(days=5), NOW, HOUR, now=NOW, minute_horizon=three_days).resolution == HOUR
    assert plan_series(NOW - timedelta(days=2), NOW, HOUR, now=NOW, minute_horizon=three_days).resolution == MINUTE


def test_recent_ranges_use_minutes_older_ones_hours():
    recent = plan_series(NOW - timedelta(hours=3), NOW, MINUTE, now=NOW)
    old = plan_series(NOW - timedelta(days=10), NOW, MINUTE, now=NOW)
    assert recent.resolution == MINUTE and recent.step == MINUTE
    assert old.resolution == HOUR and old.step == HOUR


def test_the_7_day_boundary():
    at = plan_series(NOW - timedelta(days=7), NOW, timedelta(hours=1), now=NOW)
    past = plan_series(NOW - timedelta(days=7, seconds=1), NOW, timedelta(hours=1), now=NOW)
    assert at.resolution == MINUTE
    assert past.resolution == HOUR


def test_a_pinned_resolution_plans_instead_of_the_ranges_age():
    """The 7-day chart's first bucket starts before 7 days back: by its own start it plans hours, pinned
    to the chart's minutes it plans the bucket the chart did."""
    chart = plan_series(NOW - timedelta(days=7), NOW, HOUR, now=NOW)
    first = chart.bucket_starts()[0]
    assert chart.resolution == MINUTE and first < NOW - timedelta(days=7)
    assert plan_series(first, first + HOUR, HOUR, now=NOW).resolution == HOUR
    pinned = plan_series(first, first + HOUR, HOUR, now=NOW, resolution=MINUTE)
    assert (pinned.start, pinned.step, pinned.resolution) == (first, HOUR, MINUTE)
    old = plan_series(NOW - timedelta(hours=3), NOW, timedelta(seconds=90), now=NOW, resolution=HOUR)
    assert (old.resolution, old.step) == (HOUR, HOUR)  # the step still rounds up to it


def test_a_series_is_read_only_in_minutes_or_hours():
    for resolution in (timedelta(seconds=30), 5 * MINUTE, timedelta(days=1)):
        with pytest.raises(ValueError):
            plan_series(NOW - timedelta(hours=1), NOW, HOUR, now=NOW, resolution=resolution)
    assert plan_series(NOW - timedelta(hours=1), NOW, HOUR, now=NOW, resolution=timedelta(seconds=60)).resolution == MINUTE


def test_step_rounds_up_to_the_resolution():
    assert plan_series(NOW - timedelta(hours=1), NOW, timedelta(seconds=90), now=NOW).step == 2 * MINUTE
    assert plan_series(NOW - timedelta(days=9), NOW, timedelta(minutes=61), now=NOW).step == 2 * HOUR


def test_start_floors_to_the_step_since_the_epoch_and_end_is_exclusive():
    plan = plan_series(
        datetime(2026, 10, 21, 10, 7, tzinfo=timezone.utc), datetime(2026, 10, 21, 10, 15, tzinfo=timezone.utc),
        timedelta(minutes=5), now=NOW,
    )
    assert plan.start == datetime(2026, 10, 21, 10, 5, tzinfo=timezone.utc)
    assert plan.bucket_starts() == [
        datetime(2026, 10, 21, 10, 5, tzinfo=timezone.utc),
        datetime(2026, 10, 21, 10, 10, tzinfo=timezone.utc),
    ]
    assert plan.bucket_of(datetime(2026, 10, 21, 10, 14, 59, tzinfo=timezone.utc)) == plan.bucket_starts()[1]
    assert plan.bucket_of(datetime(2026, 10, 21, 10, 15, tzinfo=timezone.utc)) is None


def test_a_span_counts_by_its_minute():
    plan = plan_series(
        datetime(2026, 10, 21, 10, 0, tzinfo=timezone.utc), datetime(2026, 10, 21, 10, 2, 30, tzinfo=timezone.utc),
        MINUTE, now=NOW,
    )
    # 10:02:45 floors to 10:02, which is before end (10:02:30), so it counts.
    assert plan.bucket_of(datetime(2026, 10, 21, 10, 2, 45, tzinfo=timezone.utc)) == datetime(
        2026, 10, 21, 10, 2, tzinfo=timezone.utc,
    )


def test_naive_times_are_utc():
    naive = plan_series(datetime(2026, 10, 21, 10, 0), datetime(2026, 10, 21, 11, 0), MINUTE, now=NOW)
    assert naive.start.tzinfo is not None and naive.start.hour == 10


def test_bad_or_oversized_series_are_rejected():
    with pytest.raises(ValueError):
        plan_series(NOW, NOW - timedelta(minutes=1), MINUTE, now=NOW)
    with pytest.raises(ValueError):
        plan_series(NOW - timedelta(hours=1), NOW, timedelta(0), now=NOW)
    with pytest.raises(ValueError):
        plan_series(NOW - timedelta(days=6, hours=23), NOW + timedelta(days=1), MINUTE, now=NOW)


def test_lookup_window_defaults_and_cap():
    start, end = lookup_window(None, None, now=NOW)
    assert (start, end) == (NOW - timedelta(hours=1), NOW)
    with pytest.raises(ValueError):
        lookup_window(NOW - timedelta(days=8), NOW)


# --- the latency histogram ----------------------------------------------------------


def test_bucket_boundaries_follow_otel_scale_5():
    assert histogram.bucket_index(1.0) == -1  # 1.0 is the upper bound of bucket -1
    assert histogram.bucket_index(1.0001) == 0
    assert histogram.bucket_index(4.0) == 63  # exact powers of two stay exact
    assert histogram.bucket_index(2 ** (1 / 32) * 1.0001) == 1
    assert histogram.bucket_index(0.0) == histogram.ZERO_BUCKET
    assert histogram.bucket_value(histogram.ZERO_BUCKET) == 0.0


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_percentiles_are_within_1_1_percent_of_exact(seed):
    rng = random.Random(seed)
    values = [rng.lognormvariate(math.log(80), 0.9) for _ in range(5000)]
    buckets: dict[int, float] = {}
    for v in values:
        histogram.add(buckets, v)
    ordered = sorted(values)
    for q in (0.5, 0.95, 0.99):
        exact = ordered[math.ceil(q * len(ordered)) - 1]
        assert histogram.quantile(buckets, q) == pytest.approx(exact, rel=0.011)


def test_weights_count_in_percentiles():
    buckets: dict[int, float] = {}
    for _ in range(9):
        histogram.add(buckets, 10.0)
    histogram.add(buckets, 1000.0, weight=100.0)  # one sampled span standing for 100
    assert histogram.quantile(buckets, 0.5) == pytest.approx(1000.0, rel=0.011)


def test_merge_adds_counts_and_empty_has_no_percentile():
    a, b = {}, {}
    histogram.add(a, 5.0)
    histogram.add(b, 5.0, weight=2.0)
    merged = histogram.merge([a, b])
    assert merged == {histogram.bucket_index(5.0): 3.0}
    assert histogram.quantile({}, 0.99) is None


def test_weight_above_leaves_the_thresholds_own_bucket_under_it():
    index = histogram.bucket_index(300.0)
    buckets = {index - 1: 1.0, index: 2.0, index + 1: 4.0, index + 2: 8.0}
    assert histogram.weight_above(buckets, 300.0) == 12.0
    assert histogram.weight_above(buckets, histogram.bucket_value(index)) == 12.0  # anywhere inside it
    assert histogram.weight_above(buckets, histogram.bucket_value(index - 1)) == 14.0  # one bucket lower
    assert histogram.weight_above(buckets, histogram.bucket_value(index + 1)) == 8.0  # one bucket higher


def test_weight_above_at_exactly_the_threshold_and_inside_its_bucket():
    buckets: dict[int, float] = {}
    histogram.add(buckets, 300.0)  # met the promise
    histogram.add(buckets, 304.0)  # over by less than the histogram can see
    assert histogram.weight_above(buckets, 300.0) == 0.0
    histogram.add(buckets, 305.0, weight=3.0)  # the next bucket
    assert histogram.weight_above(buckets, 300.0) == 3.0


@pytest.mark.parametrize("exponent", range(-9, 31))
def test_weight_above_at_powers_of_two_which_end_a_bucket(exponent):
    threshold = 2.0**exponent
    buckets: dict[int, float] = {}
    histogram.add(buckets, threshold * 0.9999)
    histogram.add(buckets, threshold)
    assert histogram.weight_above(buckets, threshold) == 0.0
    histogram.add(buckets, threshold * 1.0001)
    assert histogram.weight_above(buckets, threshold) == 1.0


def test_weight_above_at_the_zero_bucket_and_the_smallest_duration():
    buckets: dict[int, float] = {}
    histogram.add(buckets, 0.0, weight=2.0)
    histogram.add(buckets, histogram.ZERO_THRESHOLD_MS, weight=3.0)  # also the zero bucket
    assert histogram.weight_above(buckets, histogram.ZERO_THRESHOLD_MS) == 0.0
    assert histogram.weight_above(buckets, 0.0) == 0.0
    histogram.add(buckets, 0.0010001, weight=5.0)
    assert histogram.weight_above(buckets, histogram.ZERO_THRESHOLD_MS) == 5.0
    assert histogram.weight_above(buckets, 0.0) == 5.0


def test_weight_above_counts_sampling_weights_and_an_empty_histogram_has_none():
    buckets: dict[int, float] = {}
    histogram.add(buckets, 10.0, weight=90.0)
    histogram.add(buckets, 1000.0, weight=10.0)  # one sampled span standing for 10
    assert histogram.weight_above(buckets, 500.0) == 10.0
    assert histogram.weight_above({}, 500.0) == 0.0


def test_weight_above_a_bucket_is_weight_above_any_threshold_in_it():
    index = histogram.bucket_index(300.0)
    buckets = {histogram.ZERO_BUCKET: 16.0, index - 1: 1.0, index: 2.0, index + 1: 4.0, index + 2: 8.0}
    assert histogram.weight_above_bucket(buckets, index) == 12.0
    assert histogram.weight_above_bucket(buckets, index + 2) == 0.0
    assert histogram.weight_above_bucket(buckets, histogram.ZERO_BUCKET) == 15.0
    for threshold in (300.0, histogram.bucket_value(index), histogram.bucket_upper(index)):
        assert histogram.weight_above(buckets, threshold) == histogram.weight_above_bucket(buckets, index)
    assert histogram.weight_above_bucket({}, index) == 0.0


@pytest.mark.parametrize("index", [*range(-319, 700, 7), histogram.bucket_index(300.0), histogram.bucket_index(1000.0)])
def test_a_buckets_upper_edge_is_where_the_next_one_starts(index):
    edge = histogram.bucket_upper(index)
    assert histogram.bucket_index(edge * (1 - 1e-12)) == index
    assert histogram.bucket_index(edge * (1 + 1e-12)) == index + 1


def test_the_upper_edges_of_300_ms_a_power_of_two_and_the_zero_bucket():
    index = histogram.bucket_index(300.0)
    assert histogram.bucket_upper(index) == 304.4370214406966  # a 300 ms SLO's slow is slower than this
    assert histogram.bucket_index(304.4370214406966) == index  # which its bucket holds
    assert histogram.bucket_upper(histogram.bucket_index(4.0)) == 4.0  # exact powers of two stay exact
    assert histogram.bucket_upper(histogram.ZERO_BUCKET) == histogram.ZERO_THRESHOLD_MS
    assert histogram.bucket_index(histogram.ZERO_THRESHOLD_MS * 1.0001) > histogram.ZERO_BUCKET


def test_a_quantiles_bucket_is_where_the_weight_reaches_it():
    buckets = {10: 98.0, 20: 1.0, 30: 1.0}
    assert histogram.quantile_index(buckets, 0.5) == 10
    assert histogram.quantile_index(buckets, 0.99) == 20  # 99 of 100 reached in bucket 20
    assert histogram.quantile_index(buckets, 1.0) == 30
    assert histogram.quantile_index({}, 0.99) is None
    assert histogram.quantile_index({10: 0.0}, 0.99) is None


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_a_quantile_is_reported_from_its_bucket(seed):
    rng = random.Random(seed)
    buckets: dict[int, float] = {}
    for _ in range(2000):
        histogram.add(buckets, rng.lognormvariate(math.log(80), 0.9), weight=rng.choice([1.0, 0.1, 2.5, 10.0]))
    histogram.add(buckets, 0.0, weight=3.0)
    for q in (0.001, 0.5, 0.9, 0.99, 0.999, 1.0):
        index = histogram.quantile_index(buckets, q)
        assert histogram.quantile(buckets, q) == histogram.bucket_value(index)
        assert histogram.bucket_index(histogram.quantile(buckets, q)) == index


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_a_slow_share_within_the_budget_agrees_with_the_quantile(seed):
    """The verdict from counting and the verdict from the percentile can't disagree: at most
    1 - q of the weight is over T exactly when the q quantile's bucket is T's or below."""
    rng = random.Random(seed)
    buckets: dict[int, float] = {}
    for _ in range(5000):
        histogram.add(buckets, rng.lognormvariate(math.log(80), 0.9), weight=rng.choice([1.0, 1.0, 1.0, 10.0]))
    total = sum(buckets.values())
    for q in (0.5, 0.9, 0.99, 0.999):
        at = histogram.bucket_index(histogram.quantile(buckets, q))
        for index in buckets:
            threshold = histogram.bucket_value(index)
            within = histogram.weight_above(buckets, threshold) <= (1 - q) * total
            assert within == (at <= index), (q, index)


# --- attribute read-back ----------------------------------------------------------


def test_read_back_keeps_types_the_way_every_store_returns_them():
    assert read_back("x") == "x"
    assert read_back(False) is False
    assert read_back(500) == 500 and isinstance(read_back(500.0), int)
    assert read_back(1.5) == 1.5
    assert read_back([1, "a"]) == '[1,"a"]'
    assert read_back({"b": 1, "a": 2}) == '{"a":2,"b":1}'
    assert read_back(b"\x00\x01") == "AAE="
    assert read_back(None) is None
    assert read_back_all({"keep": 1, "drop": None}) == {"keep": 1}


# --- a span's status code in a count ------------------------------------------------------


@pytest.mark.parametrize(("attributes", "columns"), STATUS_CASES)
def test_a_status_code_is_read_as_clickhouses_columns_hold_it(attributes, columns):
    """What memory counts by, and Postgres's SQL reads the same: the first key holding a whole number in range."""
    assert status_codes(attributes) == codes(columns)


def test_a_span_is_counted_under_its_grpc_code_else_its_http_code():
    """gRPC answers HTTP 200 whatever the call did: its own code says what happened."""
    assert status_key({"http.status_code": 200, "rpc.grpc.status_code": 14}) == ("grpc", 14)
    assert status_key({"http.response.status_code": "503.0"}) == ("http", 503)
    assert status_key({"rpc.grpc.status_code": 0}) == ("grpc", 0)
    assert status_key({"http.method": "GET"}) == (None, None)


def test_a_count_by_status_sums_its_groups_heaviest_first():
    rows = [(503, None, 2, 2.0, 1.0), (None, 14, 1, 4.0, 4.0), (None, None, 3, 3.0, 1.0), (503, None, 1, 1.0, 1.0),
            (500, None, 0, 0.0, 0.0)]
    count = span_count(rows, cap=10, by=SpanGroupBy.STATUS)
    assert [(g.scheme, g.code, g.spans, g.weight) for g in count.groups] == [
        ("grpc", 14, 1, 4.0), ("http", 503, 3, 3.0), (None, None, 3, 3.0),  # ties on weight: HTTP, gRPC, none
    ]
    assert (count.spans, count.weight, count.heaviest, count.capped) == (7, 10.0, 4.0, False)
    assert span_count(rows, cap=7, by=None) == count.model_copy(update={"groups": None, "capped": True})
    assert span_count([], cap=7, by=SpanGroupBy.STATUS) == SpanCount(spans=0, weight=0.0, heaviest=0.0, capped=False, groups=[])


# --- which keys count only their entry spans ------------------------------------------


def test_what_a_key_counts_is_decided_from_now_and_within_what_retention_holds():
    assert timedelta(days=90) == ENTRY_LOOKBACK  # the longest window an SLO can be created with
    assert entry_cutoff(NOW) == NOW - timedelta(days=90)
    assert entry_cutoff(NOW, NOW - timedelta(days=7)) == NOW - timedelta(days=7)
    assert entry_cutoff(NOW, NOW - timedelta(days=395)) == NOW - timedelta(days=90)


def test_a_whole_service_has_entries_when_any_of_its_operations_does():
    served, calls, whole, other = (
        OperationKey("a", "served"), OperationKey("a", "calls"), OperationKey("a", None), OperationKey("b", None),
    )

    assert keys_with_entries([served, calls, whole, other], [("a", "served")]) == {served, whole}
    assert keys_with_entries([calls, whole], [("a", "")]) == {whole}  # a service read whole comes back under ''
    assert keys_with_entries([served, whole], []) == set()
