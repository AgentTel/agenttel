"""A span's self and child time, as a trace's page and both trace routes give them.

Child time is how long a span had a direct child running: the union of its children's
[start, end], each clipped to the span's own, at most its duration. Self time is the rest.
The first cases are the scenarios of jaeger-ui's own tests of its self time
(packages/jaeger-ui/src/utils/compute-span-self-time.test.ts), a parent 0-100 ms unless
said otherwise.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.models.telemetry_store import SpanRecord
from agenttel_server.platform.telemetry_store.traces import self_and_child_times

T0 = datetime(2026, 11, 10, 9, 0, tzinfo=timezone.utc)


def _span(
    span_id: str, start_ms: float, end_ms: float, parent: str = "", *, duration_ms: float | None = None,
) -> SpanRecord:
    return SpanRecord(
        trace_id="t", span_id=span_id, parent_span_id=parent, service_name="svc", operation_name=span_id,
        start_time=T0 + timedelta(milliseconds=start_ms), end_time=T0 + timedelta(milliseconds=end_ms),
        duration_ms=end_ms - start_ms if duration_ms is None else duration_ms,
    )


def _parent_with(children: list[tuple[float, float]], parent: tuple[float, float] = (0, 100)) -> list[SpanRecord]:
    return [_span("p", *parent), *(_span(f"c{i}", s, e, "p") for i, (s, e) in enumerate(children))]


@pytest.mark.parametrize(("parent", "children", "self_ms"), [
    pytest.param((0, 100), [], 100, id="a leaf"),
    pytest.param((0, 100), [(10, 50)], 60, id="one child"),
    pytest.param((0, 100), [(10, 30), (50, 70)], 60, id="two apart"),
    pytest.param((0, 100), [(10, 60), (30, 80)], 30, id="two overlapping count once"),
    pytest.param((0, 100), [(50, 150)], 50, id="one running past the parent counts up to its end"),
    pytest.param((0, 100), [(120, 150)], 100, id="one after the parent's end counts for nothing"),
    pytest.param((0, 100), [(10, 70), (20, 50)], 40, id="one inside the one before"),
    pytest.param((0, 100), [(0, 100)], 0, id="one as long as the parent"),
    pytest.param((0, 100), [(0, 60), (0, 120)], 0, id="two from the start, one running past"),
    pytest.param((0, 100), [(10, 40), (30, 60), (70, 90)], 30, id="three, two overlapping"),
    pytest.param((10, 50), [(0, 100)], 0, id="one covering the parent"),
])
def test_jaeger_scenarios(parent: tuple[float, float], children: list[tuple[float, float]], self_ms: float):
    got = self_and_child_times(_parent_with(children, parent))["p"]
    duration = parent[1] - parent[0]
    assert got.self_ms == pytest.approx(self_ms)
    assert got.child_ms == pytest.approx(duration - self_ms)


def test_side_by_side_children_are_not_counted_twice():
    # 0-30 and 10-40 run side by side: 40 ms, then 70-90 adds 20. The plain sum is 80 ms.
    got = self_and_child_times(_parent_with([(0, 30), (10, 40), (70, 90)]))["p"]
    assert (got.self_ms, got.child_ms) == pytest.approx((40, 60))


def test_the_trace_on_the_span_panel():
    """POST /checkout's GET /stock and GET /price overlap by 0.8 s, then it calls POST /charge."""
    spans = [
        _span("checkout", 0, 4000),
        _span("stock", 0, 1200, "checkout"),
        _span("price", 400, 1600, "checkout"),
        _span("charge", 2800, 3600, "checkout"),
        _span("cards", 3000, 3400, "charge"),
    ]
    times = self_and_child_times(spans)
    assert times["checkout"] == (1600.0, 2400.0)  # the plain sum gave a 3.2 s child time, 0.8 s self
    assert times["charge"] == (400.0, 400.0)
    for leaf, duration in (("stock", 1200.0), ("price", 1200.0), ("cards", 400.0)):
        assert times[leaf] == (duration, 0.0)


def test_a_grandchild_counts_for_its_own_parent_only():
    # g is c's child, sent with a skewed clock: it starts after c has ended, inside p.
    spans = [_span("p", 0, 100), _span("c", 10, 20, "p"), _span("g", 50, 90, "c")]
    times = self_and_child_times(spans)
    assert times["p"] == (90.0, 10.0)  # only c; g would have made it 50
    assert times["c"] == (10.0, 0.0)  # clipped to c, g adds nothing


def test_a_child_sent_twice_counts_once():
    spans = [*_parent_with([(10, 40)]), _span("c0", 10, 40, "p")]
    assert self_and_child_times(spans)["p"] == (70.0, 30.0)


def test_a_span_naming_itself_as_parent_is_not_its_own_child():
    assert self_and_child_times([_span("p", 0, 100, "p")])["p"] == (100.0, 0.0)


def test_an_orphan_gets_its_own_figures_and_counts_for_no_one():
    spans = [_span("p", 0, 100), _span("o", 10, 60, "gone"), _span("k", 20, 30, "o")]
    times = self_and_child_times(spans)
    assert times["p"] == (100.0, 0.0)
    assert times["o"] == (40.0, 10.0)


def test_a_child_without_length_adds_nothing():
    assert self_and_child_times(_parent_with([(50, 50)]))["p"] == (100.0, 0.0)


def test_a_duration_shorter_than_the_times_caps_child_time():
    # /api/ingest/spans takes duration_ms apart from the two times, so they can disagree.
    spans = [_span("p", 0, 100, duration_ms=80), _span("c", 0, 90, "p")]
    assert self_and_child_times(spans)["p"] == (0.0, 80.0)


def test_under_a_millisecond_is_kept():
    spans = [_span("p", 0, 10), _span("c", 2, 2.4, "p")]
    got = self_and_child_times(spans)["p"]
    assert got.child_ms == pytest.approx(0.4)
    assert got.self_ms == pytest.approx(9.6)


def test_every_span_is_in_and_its_two_figures_add_up_to_its_duration():
    spans = [
        _span("p", 0, 100), _span("a", 0, 60, "p"), _span("b", 30, 130, "p"),
        _span("c", 5, 25, "a"), _span("d", 10, 15, "a"), _span("e", -20, 40, "b"),
        _span("f", 70, 80, "e"), _span("x", 0, 100, duration_ms=10), _span("y", 0, 50, "x"),
    ]
    times = self_and_child_times(spans)
    assert set(times) == {s.span_id for s in spans}
    for span in spans:
        got = times[span.span_id]
        assert got.self_ms >= 0 and got.child_ms >= 0
        assert got.self_ms + got.child_ms == pytest.approx(span.duration_ms)


def test_no_spans():
    assert self_and_child_times([]) == {}
