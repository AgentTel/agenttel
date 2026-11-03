"""Ingest rules for spans (platform/telemetry/span_records.py): pure functions, no I/O."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.models.telemetry_store import SpanRecord
from agenttel_server.platform.telemetry.span_records import (
    FUTURE_TOLERANCE,
    MAX_ATTRIBUTES,
    MAX_EVENTS,
    MAX_SAMPLE_WEIGHT,
    MAX_VALUE_CHARS,
    OTHER_OPERATION,
    TRUNCATED_MARKER,
    apply_operation_cap,
    build_span_records,
    dedup_token,
    operation_name,
    sample_weight,
    span_kind,
    span_times,
    typed_attributes,
)

NOW = datetime(2026, 10, 21, 12, 0, tzinfo=timezone.utc)


def _build(*spans: dict, retention_days: int = 7):
    return build_span_records(spans, now=NOW, raw_retention_days=retention_days)


# --- time ---------------------------------------------------------------------------


def test_end_time_wins_and_start_comes_from_the_span():
    start, end = span_times({"start_time": "2026-10-21T11:00:00Z", "end_time": "2026-10-21T11:00:01Z"}, NOW)
    assert (start, end) == (NOW - timedelta(hours=1), NOW - timedelta(hours=1) + timedelta(seconds=1))


def test_end_is_start_plus_duration_when_missing():
    start, end = span_times({"start_time": "2026-10-21T11:00:00+00:00", "duration_ms": 250}, NOW)
    assert end - start == timedelta(milliseconds=250)
    assert start == NOW - timedelta(hours=1)


def test_recorded_at_then_now_when_the_span_has_no_times():
    _, end = span_times({"recorded_at": "2026-10-21T11:30:00", "duration_ms": 10}, NOW)
    assert end == NOW - timedelta(minutes=30)  # naive times are UTC
    start, end = span_times({"duration_ms": 10}, NOW)
    assert end == NOW and end - start == timedelta(milliseconds=10)


def test_a_client_clock_running_ahead_is_clamped_to_now():
    ahead = NOW + FUTURE_TOLERANCE + timedelta(seconds=1)
    start, end = span_times({"end_time": ahead.isoformat(), "duration_ms": 5}, NOW)
    assert end == NOW and start == NOW - timedelta(milliseconds=5)
    _, end = span_times({"end_time": (NOW + timedelta(minutes=1)).isoformat()}, NOW)
    assert end == NOW + timedelta(minutes=1)  # within tolerance: kept


def test_unparseable_times_fall_back():
    _, end = span_times({"end_time": "yesterday", "start_time": "nope"}, NOW)
    assert end == NOW


# --- sampling weight --------------------------------------------------------


@pytest.mark.parametrize(("trace_state", "weight"), [
    ("ot=th:8", 2.0),  # rejects half: each kept span stands for 2
    ("ot=th:c", 4.0),
    ("ot=th:0", 1.0),
    ("vendor=x,ot=rv:abc;th:8", 2.0),
])
def test_tracestate_threshold_gives_the_adjusted_count(trace_state, weight):
    assert sample_weight({"trace_state": trace_state}) == (pytest.approx(weight), True)


def test_sample_rate_attribute_when_there_is_no_threshold():
    assert sample_weight({"attributes": {"SampleRate": 10}}) == (10.0, True)
    assert sample_weight({"attributes": {"SampleRate": "20"}}) == (20.0, True)


@pytest.mark.parametrize("rate", [0.5, "lots", None])
def test_unusable_sample_rate_counts_once_and_is_reported(rate):
    assert sample_weight({"attributes": {"SampleRate": rate}}) == (1.0, False)


def test_unsampled_spans_weigh_one():
    assert sample_weight({}) == (1.0, True)
    assert sample_weight({"trace_state": "ot=rv:abc"}) == (1.0, True)


# --- operation names --------------------------------------------------------


def test_server_span_named_with_a_raw_path_gets_its_route():
    span = {
        "operation_name": "GET /users/12345/orders",
        "span_kind": "SERVER",
        "attributes": {"http.route": "/users/{id}/orders"},
    }
    assert operation_name(span) == "GET /users/{id}/orders"


def test_route_rename_takes_the_method_attribute_and_handles_uuids():
    span = {
        "operation_name": "/carts/3f2b8c1e-1a2b-4c3d-8e9f-0a1b2c3d4e5f",
        "span_kind": 2,
        "attributes": {"http.route": "/carts/:id", "http.request.method": "delete"},
    }
    assert operation_name(span) == "DELETE /carts/:id"


@pytest.mark.parametrize("span", [
    {"operation_name": "GET /users/123", "span_kind": "CLIENT", "attributes": {"http.route": "/users/{id}"}},
    {"operation_name": "GET /users/123", "span_kind": "SERVER", "attributes": {}},
    {"operation_name": "GET /users/{id}", "span_kind": "SERVER", "attributes": {"http.route": "/users/{id}"}},
    {"operation_name": "GET /v2/health", "span_kind": "SERVER", "attributes": {"http.route": "/v2/health"}},
])
def test_other_names_are_kept(span):
    assert operation_name(span) == span["operation_name"]


# --- attributes ---------------------------------------------------------------------


def test_known_keys_take_their_registry_types():
    attributes, truncated = typed_attributes({
        "agenttel.baseline.latency_p99_ms": "150",
        "agenttel.anomaly.detected": "true",
        "agenttel.topology.tier": 1,
        "http.route": "/x",
        "custom.key": "42",
    })
    assert attributes == {
        "agenttel.baseline.latency_p99_ms": 150.0,
        "agenttel.anomaly.detected": True,
        "agenttel.topology.tier": "1",
        "http.route": "/x",
        "custom.key": "42",  # unknown keys keep what the client sent
    }
    assert truncated == 0


def test_values_that_dont_convert_are_kept_as_sent():
    attributes, _ = typed_attributes({
        "agenttel.baseline.latency_p99_ms": "fast",
        "agenttel.anomaly.detected": "maybe",
    })
    assert attributes == {"agenttel.baseline.latency_p99_ms": "fast", "agenttel.anomaly.detected": "maybe"}


def test_attribute_count_and_value_length_are_capped():
    many = {f"k{i}": i for i in range(MAX_ATTRIBUTES + 5)}
    many["k0"] = "x" * (MAX_VALUE_CHARS + 10)
    attributes, truncated = typed_attributes(many)
    assert len(attributes) == MAX_ATTRIBUTES
    assert truncated == 5 + 1
    assert len(attributes["k0"]) == MAX_VALUE_CHARS and attributes["k0"].endswith(TRUNCATED_MARKER)


def test_none_values_are_dropped():
    assert typed_attributes({"a": None, "b": 1}) == ({"b": 1}, 0)


# --- whole spans --------------------------------------------------------------------


def test_build_applies_every_rule():
    result = _build({
        "trace_id": "t", "span_id": "s", "parent_span_id": "p",
        "service_name": "checkout", "operation_name": "GET /orders/42", "span_kind": "SERVER",
        "end_time": (NOW - timedelta(minutes=1)).isoformat(), "duration_ms": 30,
        "status_code": 500, "status_message": "boom", "trace_state": "ot=th:8",
        "attributes": {"http.route": "/orders/{id}", "agenttel.baseline.latency_p99_ms": "40"},
        "resource_attributes": {"service.version": 3},
        "events": [{"name": "e"}] * (MAX_EVENTS + 2),
    })
    [record] = result.records
    assert record.operation_name == "GET /orders/{id}"
    assert record.is_error and record.status_code == 2 and record.status_message == "boom"
    assert record.sample_weight == pytest.approx(2.0)
    assert record.attributes["agenttel.baseline.latency_p99_ms"] == 40.0
    assert record.resource_attributes == {"service.version": "3"}
    assert len(record.events) == MAX_EVENTS
    assert record.end_time - record.start_time == timedelta(milliseconds=30)
    assert (result.rejected, result.truncated, result.invalid_weights) == (0, 2, 0)


def test_spans_older_than_raw_retention_are_rejected():
    result = _build(
        {"service_name": "a", "operation_name": "op", "end_time": (NOW - timedelta(days=8)).isoformat()},
        {"service_name": "a", "operation_name": "op", "end_time": (NOW - timedelta(days=6)).isoformat()},
    )
    assert result.rejected == 1 and len(result.records) == 1


def test_spans_without_service_or_name_are_skipped_not_rejected():
    result = _build({"service_name": "", "operation_name": "op"}, {"service_name": "a"})
    assert (result.records, result.rejected) == ([], 0)


def test_missing_ids_are_generated_and_the_trace_defaults_to_the_span():
    [record] = _build({"service_name": "a", "operation_name": "op"}).records
    assert record.span_id and record.trace_id == record.span_id and record.parent_span_id == ""


def test_invalid_weights_are_counted():
    result = _build({"service_name": "a", "operation_name": "op", "attributes": {"SampleRate": 0}})
    assert result.invalid_weights == 1 and result.records[0].sample_weight == 1.0


# --- cap and dedup ------------------------------------------------------------------


def _record(service: str, operation: str, span_id: str = "s") -> SpanRecord:
    return SpanRecord(
        trace_id="t", span_id=span_id, service_name=service, operation_name=operation,
        start_time=NOW, end_time=NOW, duration_ms=1.0,
    )


def test_operations_past_the_cap_become_other():
    known = {"a": {"op1"}}
    records = [_record("a", "op1"), _record("a", "op2"), _record("a", "op3"), _record("a", "op2"), _record("b", "x")]
    renamed = apply_operation_cap(records, known, cap=2)
    assert [r.operation_name for r in records] == ["op1", "op2", OTHER_OPERATION, "op2", "x"]
    assert renamed == 1
    assert known == {"a": {"op1", "op2"}, "b": {"x"}}


def test_dedup_token_ignores_order_and_depends_on_tenant():
    one, two = _record("a", "op", "s1"), _record("a", "op", "s2")
    assert dedup_token("t1", [one, two]) == dedup_token("t1", [two, one])
    assert dedup_token("t1", [one, two]) != dedup_token("t2", [one, two])
    assert dedup_token("t1", [one]) != dedup_token("t1", [one, two])



@pytest.mark.parametrize("bad", [float("nan"), float("inf"), -5.0, "slow"])
def test_unusable_durations_come_from_the_span_times(bad):
    start = NOW - timedelta(seconds=1)
    [record] = _build({
        "service_name": "a", "operation_name": "op", "duration_ms": bad,
        "start_time": start.isoformat(), "end_time": (start + timedelta(milliseconds=40)).isoformat(),
    }).records
    assert record.duration_ms == pytest.approx(40.0)


def test_an_unusable_duration_without_times_is_zero():
    [record] = _build({"service_name": "a", "operation_name": "op", "duration_ms": float("nan")}).records
    assert record.duration_ms == 0.0



@pytest.mark.parametrize(("span", "weight"), [
    ({"attributes": {"SampleRate": float("inf")}}, 1.0),
    ({"attributes": {"SampleRate": float("nan")}}, 1.0),
    ({"attributes": {"SampleRate": 5e9}}, MAX_SAMPLE_WEIGHT),
    ({"trace_state": "ot=th:fffffffffffffc"}, MAX_SAMPLE_WEIGHT),  # 2^54 without the cap
])
def test_weights_are_finite_and_capped(span, weight):
    assert sample_weight(span) == (weight, False)  # counted as unusable sampling data


@pytest.mark.parametrize("value", ["NaN", "inf", "-Infinity", float("nan"), float("inf")])
def test_non_finite_numbers_stay_text(value):
    attributes, _ = typed_attributes({"agenttel.baseline.latency_p99_ms": value, "custom": value})
    assert all(isinstance(v, str) for v in attributes.values()), attributes


def test_non_finite_numbers_in_lists_and_maps_stay_text():
    attributes, _ = typed_attributes({"custom.series": [1.0, float("nan")], "custom.map": {"x": float("-inf")}})
    assert attributes == {"custom.series": [1.0, "nan"], "custom.map": {"x": "-inf"}}


def test_non_finite_numbers_in_event_attributes_stay_text():
    [record] = _build({
        "service_name": "a", "operation_name": "op",
        "events": [{"name": "retry", "attributes": {"backoff": float("nan")}}],
    }).records
    assert record.events == [{"name": "retry", "attributes": {"backoff": "nan"}}]


def test_agenttel_resource_attributes_apply_to_every_span_unless_it_sets_its_own():
    """The SDKs put topology on the resource; discovery reads span attributes (#188)."""
    [record] = _build({
        "service_name": "a", "operation_name": "op",
        "attributes": {"agenttel.topology.team": "payments-oncall"},
        "resource_attributes": {
            "agenttel.topology.tier": "critical",
            "agenttel.topology.team": "payments",
            "service.version": "1.4.2",
        },
    }).records
    assert record.attributes["agenttel.topology.tier"] == "critical"
    assert record.attributes["agenttel.topology.team"] == "payments-oncall"  # the span's own wins
    assert "service.version" not in record.attributes  # only agenttel.* keys
    assert record.resource_attributes["agenttel.topology.tier"] == "critical"  # the resource is kept as is
@pytest.mark.parametrize(("value", "name"), [
    (2, "SERVER"), ("2", "SERVER"), ("SPAN_KIND_SERVER", "SERVER"), ("server", "SERVER"), (" Server ", "SERVER"),
    (1, "INTERNAL"), ("SPAN_KIND_CLIENT", "CLIENT"), (5, "CONSUMER"),
    (None, "UNSPECIFIED"), ("", "UNSPECIFIED"), (0, "UNSPECIFIED"), ("weird", "UNSPECIFIED"), (9, "UNSPECIFIED"),
])
def test_span_kinds_are_stored_by_their_otel_name(value, name):
    """Discovery and the SLO agent compare names (#187); a span that doesn't say isn't INTERNAL."""
    assert span_kind(value) == name
    [record] = _build({"service_name": "a", "operation_name": "op", "span_kind": value}).records
    assert record.span_kind == name
