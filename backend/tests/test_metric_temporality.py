"""to_delta and stream_id, the pure rules behind cumulative OTLP ingest. No database, no Redis, no conftest fixture:
runs with ``--noconftest`` (the one CumulativeStreams test keeps its streams in memory).

    to_delta(last, before, point): one case per outcome, for a sum and for a histogram
    stream_id: which parts of a point's metric, resource and scope make it a stream of its own
"""

from __future__ import annotations

from datetime import timedelta

import pytest

from agenttel_server.models.otlp import (
    OtlpAnyValue,
    OtlpInstrumentationScope,
    OtlpKeyValue,
    OtlpResource,
)
from agenttel_server.platform.telemetry.cumulative import (
    STALE_AFTER,
    Delta,
    Outcome,
    StreamPoint,
    stream_id,
    to_delta,
)

S = 1_000_000_000  # a second, in nanoseconds
M = 60 * S
T0 = 1_767_225_600 * S  # a whole minute; the app's start
BOUNDS = (10.0, 50.0)


def counter(at: int, value: float, start: int = T0) -> StreamPoint:
    return StreamPoint(start=start, time=at, value=value)


def histogram(at: int, count: int, total: float | None = None, start: int = T0,
              buckets: tuple[int, ...] | None = None, bounds: tuple[float, ...] = BOUNDS) -> StreamPoint:
    return StreamPoint(
        start=start, time=at, count=count, sum=count * 30.0 if total is None else total,
        bucket_counts=buckets if buckets is not None else (0, count, 0), explicit_bounds=bounds,
    )


KINDS = {
    "sum": lambda at, n, **kw: counter(at, 10.0 * n, **kw),
    "histogram": lambda at, n, **kw: histogram(at, 10 * n, **kw),
}


@pytest.fixture(params=list(KINDS))
def point(request):
    """A point of a stream counting 10 a minute from T0: ``point(at, minutes since T0, start=...)``."""
    return KINDS[request.param]


# --- to_delta: one case per row of the outcome table ------------------------------------------------------------


def test_no_reference_is_a_baseline(point):
    assert to_delta(None, None, point(T0 + M, 1)).outcome is Outcome.BASELINE
    assert to_delta(None, None, point(T0 + M, 1)).interval is None


def test_a_reference_older_than_stale_after_is_a_baseline(point):
    last = point(T0 + M, 1)
    assert to_delta(last, None, point(T0 + M + 61 * M, 62)).outcome is Outcome.BASELINE
    # exactly STALE_AFTER is not yet stale: judged by the points' own times, not a clock
    assert to_delta(last, None, point(T0 + M + 60 * M, 61)).outcome is Outcome.DELTA


def test_stale_after_is_an_hour():
    assert timedelta(hours=1) == STALE_AFTER


def test_a_point_before_the_reference_is_late(point):
    assert to_delta(point(T0 + 2 * M, 2), None, point(T0 + M, 1)).outcome is Outcome.LATE


def test_the_same_point_again_is_resent_and_gives_what_it_gave_the_first_time(point):
    first, second = point(T0 + M, 1), point(T0 + 2 * M, 2)
    once = to_delta(first, None, second)
    again = to_delta(second, first, second)
    assert again.outcome is Outcome.RESENT
    assert again.interval == once.interval and once.interval is not None
    # a resent first point had nothing before it: it stores nothing again
    resent_first = to_delta(first, None, first)
    assert resent_first.outcome is Outcome.RESENT and resent_first.interval is None


def test_the_reference_time_with_other_values_is_a_conflict(point):
    assert to_delta(point(T0 + M, 1), None, point(T0 + M, 2)).outcome is Outcome.CONFLICT


def test_a_start_moved_to_or_after_the_reference_is_its_own_interval(point):
    last = point(T0 + 20 * M, 20)
    restarted = T0 + 20 * M + 30 * S
    delta = to_delta(last, None, point(T0 + 21 * M, 1, start=restarted))
    assert delta.outcome is Outcome.OWN_INTERVAL
    assert delta.interval == point(T0 + 21 * M, 1, start=restarted)
    at_the_reference = to_delta(last, None, point(T0 + 21 * M, 1, start=T0 + 20 * M))
    assert at_the_reference.outcome is Outcome.OWN_INTERVAL


def test_a_start_moved_before_the_reference_is_a_baseline(point):
    last = point(T0 + 20 * M, 20)
    assert to_delta(last, None, point(T0 + 21 * M, 30, start=T0 + 10 * M)).outcome is Outcome.BASELINE


def test_changed_bucket_bounds_are_a_baseline():
    last = histogram(T0 + M, 10)
    assert to_delta(last, None, histogram(T0 + 2 * M, 20, bounds=(10.0, 100.0))).outcome is Outcome.BASELINE


@pytest.mark.parametrize("unknown", [0, None], ids=["no start", "start equal to time"])
def test_an_unknown_start_whose_count_fell_is_a_baseline(point, unknown):
    at = T0 + 2 * M
    start = at if unknown is None else 0
    last = point(T0 + M, 5, start=T0 + M if unknown is None else 0)
    assert to_delta(last, None, point(at, 1, start=start)).outcome is Outcome.BASELINE


def test_a_known_unchanged_start_whose_count_fell_is_a_baseline(point):
    assert to_delta(point(T0 + M, 5), None, point(T0 + 2 * M, 4)).outcome is Outcome.BASELINE


def test_a_bucket_count_that_fell_is_a_baseline():
    last = histogram(T0 + M, 10, buckets=(0, 10, 0))
    assert to_delta(last, None, histogram(T0 + 2 * M, 12, buckets=(5, 7, 0))).outcome is Outcome.BASELINE


def test_otherwise_the_difference_over_the_interval_since_the_reference():
    delta = to_delta(counter(T0 + M, 10.0), None, counter(T0 + 2 * M, 25.0))
    assert delta.outcome is Outcome.DELTA
    assert delta.interval == StreamPoint(start=T0 + M, time=T0 + 2 * M, value=15.0)

    delta = to_delta(histogram(T0 + M, 10, buckets=(1, 9, 0)), None, histogram(T0 + 2 * M, 30, buckets=(2, 25, 3)))
    assert delta.outcome is Outcome.DELTA
    assert delta.interval == StreamPoint(
        start=T0 + M, time=T0 + 2 * M, count=20, sum=600.0, bucket_counts=(1, 16, 3), explicit_bounds=BOUNDS,
    )


@pytest.mark.parametrize("start", [0, "time"], ids=["no start", "start equal to time"])
def test_an_unknown_start_that_keeps_counting_is_a_delta(start):
    first, second = T0 + M, T0 + 2 * M
    last = counter(first, 10.0, start=first if start == "time" else 0)
    delta = to_delta(last, None, counter(second, 20.0, start=second if start == "time" else 0))
    assert delta.outcome is Outcome.DELTA and delta.interval.value == 10.0


def test_a_histogram_whose_sum_falls_is_still_a_delta():
    """Negative values recorded: the sum falls, the counts don't."""
    delta = to_delta(histogram(T0 + M, 10, total=-5.0), None, histogram(T0 + 2 * M, 20, total=-50.0))
    assert delta.outcome is Outcome.DELTA
    assert (delta.interval.count, delta.interval.sum) == (10, -45.0)


def test_a_histogram_with_no_sum_gives_no_sum():
    last = StreamPoint(start=T0, time=T0 + M, count=10, bucket_counts=(0, 10, 0), explicit_bounds=BOUNDS)
    delta = to_delta(last, None, StreamPoint(start=T0, time=T0 + 2 * M, count=20, bucket_counts=(0, 20, 0),
                                             explicit_bounds=BOUNDS))
    assert delta.outcome is Outcome.DELTA and delta.interval.count == 10 and delta.interval.sum is None
    # one of the two with a sum is still no sum
    with_one = to_delta(histogram(T0 + M, 10), None, StreamPoint(
        start=T0, time=T0 + 2 * M, count=20, bucket_counts=(0, 20, 0), explicit_bounds=BOUNDS,
    ))
    assert with_one.interval.sum is None


async def test_the_same_point_twice_in_one_request_is_stored_once(point, monkeypatch):
    """A duplicate within one request is no resend: its interval was already counted by the first copy."""
    from agenttel_server.platform.redis_client import redis_client
    from agenttel_server.platform.telemetry.cumulative import CumulativeStreams

    monkeypatch.setattr(redis_client, "_client", None)
    streams = CumulativeStreams()
    await streams.observe("t1", [("s1", point(T0 + M, 1))])
    twice = [("s1", point(T0 + 2 * M, 2))] * 2
    first = await streams.observe("t1", twice)
    assert [d.outcome for d in first] == [Outcome.DELTA, Outcome.RESENT] and first[1].interval is None
    assert await streams.observe("t1", twice) == [Delta(Outcome.RESENT, first[0].interval), Delta(Outcome.RESENT)]


def test_a_point_round_trips_through_its_blob():
    for one in (counter(T0 + M, 12.5), histogram(T0 + M, 10), StreamPoint(start=0, time=T0 + 1, count=0)):
        assert StreamPoint.from_blob(one.to_blob()) == one


# --- stream_id ------------------------------------------------------------------------------------------------


def _kv(key: str, value: object) -> OtlpKeyValue:
    if isinstance(value, int):
        return OtlpKeyValue(key=key, value=OtlpAnyValue(int_value=value))
    return OtlpKeyValue(key=key, value=OtlpAnyValue(string_value=str(value)))


RESOURCE = [_kv("service.name", "shop"), _kv("service.instance.id", "a")]
SCOPE = ("app", "1.0.0")
POINT = [_kv("http.route", "/users/:id"), _kv("http.response.status_code", 200)]


def _id(tenant="t1", resource=RESOURCE, scope=SCOPE, name="orders.placed", unit="", kind="sum", attrs=POINT) -> str:
    return stream_id(
        tenant, OtlpResource(attributes=list(resource)),
        OtlpInstrumentationScope(name=scope[0], version=scope[1]) if scope else None, name, unit, kind, list(attrs),
    )


def test_a_stream_id_changes_with_every_identifying_part():
    base = _id()
    assert len({
        base,
        _id(resource=[RESOURCE[0], _kv("service.instance.id", "b")]),
        _id(resource=RESOURCE + [_kv("host.name", "h1")]),
        _id(scope=("app", "1.0.1")),
        _id(scope=("other", "1.0.0")),
        _id(scope=None),
        _id(name="orders.shipped"),
        _id(unit="ms"),
        _id(unit="s"),
        _id(kind="histogram"),
        _id(attrs=[POINT[0], _kv("http.response.status_code", 500)]),
        _id(attrs=POINT[:1]),
        _id(attrs=[POINT[0], _kv("http.response.status_code", "200")]),  # a string is not an int
        _id(tenant="t2"),
    }) == 14


def test_a_stream_id_doesnt_change_with_attribute_order():
    assert _id(resource=RESOURCE[::-1], attrs=POINT[::-1]) == _id()


def test_a_stream_id_has_no_description():
    """The data model's description isn't identifying, and isn't an argument: two exports of one metric that
    differ only in it are one stream. The unit is identifying (above)."""
    import inspect

    assert set(inspect.signature(stream_id).parameters) == {
        "tenant_id", "resource", "scope", "metric_name", "unit", "kind", "point_attributes",
    }


def test_tenants_never_share_a_stream():
    assert _id(tenant="t1") != _id(tenant="t2")
    assert _id(tenant="t1:x") != _id(tenant="t1", name="x:orders.placed")
    assert _id(name="orders", unit="placed") != _id(name="orders.placed", unit="")
