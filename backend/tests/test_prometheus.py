"""Platform metrics on /metrics."""

from __future__ import annotations

import os
import subprocess
import sys
import textwrap
import time
import uuid

import pytest
from httpx import AsyncClient
from prometheus_client import REGISTRY
from prometheus_client.parser import text_string_to_metric_families

from agenttel_server.config import settings
from agenttel_server.platform import prometheus
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.base import (
    TelemetryQueryLimitError,
    TelemetryRetentionError,
    TelemetryStoreUnavailableError,
)


def _value(metric: str, /, **labels: str) -> float:
    return REGISTRY.get_sample_value(metric, labels) or 0.0


def _otlp(service: str, *start_ns: int) -> dict:
    return {"resourceSpans": [{
        "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
        "scopeSpans": [{"spans": [{
            "name": "GET /items", "traceId": uuid.uuid4().hex, "spanId": uuid.uuid4().hex[:16],
            "startTimeUnixNano": start, "endTimeUnixNano": start + 10_000_000, "status": {"code": 1},
        } for start in start_ns]}],
    }]}


async def test_ingest_counts_requests_spans_and_store_writes(client: AsyncClient, memory_telemetry_store):
    requests = _value("agenttel_ingest_requests_total", route="/v1/traces", code="200")
    accepted = _value("agenttel_ingest_spans_total", outcome="accepted")
    rejected = _value("agenttel_ingest_spans_total", outcome="rejected")
    writes = _value("agenttel_telemetry_store_write_seconds_count", signal="spans")
    now = time.time_ns()
    too_old = now - (settings.retention_raw_days + 1) * 86_400 * 10**9  # older than the raw retention: rejected

    response = await client.post("/v1/traces", json=_otlp(f"prom-{uuid.uuid4().hex[:6]}", now, now, too_old))

    assert response.status_code == 200
    assert _value("agenttel_ingest_requests_total", route="/v1/traces", code="200") == requests + 1
    assert _value("agenttel_ingest_spans_total", outcome="accepted") == accepted + 2
    assert _value("agenttel_ingest_spans_total", outcome="rejected") == rejected + 1
    assert _value("agenttel_telemetry_store_write_seconds_count", signal="spans") == writes + 1


async def test_a_refused_request_is_counted_with_its_code(client: AsyncClient):
    before = _value("agenttel_ingest_requests_total", route="/v1/traces", code="400")
    response = await client.post("/v1/traces", json={"resourceSpans": 5})
    assert response.status_code == 400
    assert _value("agenttel_ingest_requests_total", route="/v1/traces", code="400") == before + 1


async def test_the_endpoint_serves_the_metrics_without_tenant_labels(
    client: AsyncClient, memory_telemetry_store, isolated_test_tenant,
):
    now = time.time_ns()
    assert (await client.post("/v1/traces", json=_otlp("prom-labels", now))).status_code == 200

    response = await client.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    families = {f.name: f for f in text_string_to_metric_families(response.text)}
    assert {"agenttel_ingest_requests", "agenttel_ingest_spans", "agenttel_telemetry_store_write_seconds"} <= set(families)
    labels = {label for f in families.values() for sample in f.samples for label in sample.labels}
    assert not any("tenant" in label for label in labels)
    assert isolated_test_tenant not in response.text


def test_unknown_paths_share_one_route_label():
    assert prometheus.route_label("/v1/traces") == "/v1/traces"
    assert prometheus.route_label("/v1/anything-a-client-makes-up") == "other"


class _FailingStore:
    async def write_spans(self, tenant_id, records, dedup_token=None) -> None:
        raise TelemetryStoreUnavailableError("down")

    async def find_traces(self, tenant_id, query) -> list:
        raise TelemetryQueryLimitError("too big")

    async def apply_retention(self, retention) -> None:
        raise TelemetryRetentionError(
            ["logs partition 20261101", "spans partition 20261101", "op_latest TTL"],
            [TelemetryStoreUnavailableError("down"), TelemetryStoreUnavailableError("down"), RuntimeError("a bug")],
        )


@pytest.fixture
def failing_store():
    previous = telemetry_store.backend
    telemetry_store.set_backend(_FailingStore())
    yield
    telemetry_store.set_backend(previous)


async def test_store_failures_are_counted_by_kind(failing_store):
    unavailable = _value("agenttel_telemetry_store_errors_total", kind="unavailable")
    query_limit = _value("agenttel_telemetry_store_errors_total", kind="query_limit")
    writes = _value("agenttel_telemetry_store_write_seconds_count", signal="spans")

    with pytest.raises(TelemetryStoreUnavailableError):
        await telemetry_store.write_spans("t1", [])
    with pytest.raises(TelemetryQueryLimitError):
        await telemetry_store.find_traces("t1", None)

    assert _value("agenttel_telemetry_store_errors_total", kind="unavailable") == unavailable + 1
    assert _value("agenttel_telemetry_store_errors_total", kind="query_limit") == query_limit + 1
    assert _value("agenttel_telemetry_store_write_seconds_count", signal="spans") == writes + 1  # failed writes too


async def test_a_retention_run_counts_each_kind_of_store_error_it_met_once(failing_store):
    """A run tries every step and raises once at the end: ClickHouse down for some of them counts as a
    call that failed unavailable, as it did when the first one stopped the run; a bug counts as no kind."""
    unavailable = _value("agenttel_telemetry_store_errors_total", kind="unavailable")
    query_limit = _value("agenttel_telemetry_store_errors_total", kind="query_limit")

    with pytest.raises(TelemetryRetentionError) as raised:
        await telemetry_store.apply_retention(None)

    assert raised.value.kinds == ["unavailable"]
    assert _value("agenttel_telemetry_store_errors_total", kind="unavailable") == unavailable + 1
    assert _value("agenttel_telemetry_store_errors_total", kind="query_limit") == query_limit


def test_a_background_pass_records_its_duration_and_last_success():
    runs = _value("agenttel_background_pass_seconds_count", name="test-pass")
    started = time.time()
    with prometheus.background_pass("test-pass"):
        pass
    assert _value("agenttel_background_pass_seconds_count", name="test-pass") == runs + 1
    assert _value("agenttel_background_pass_last_success_timestamp_seconds", name="test-pass") >= started


def test_a_failed_background_pass_is_not_a_success():
    with prometheus.background_pass("test-failing-pass"):
        pass
    last = _value("agenttel_background_pass_last_success_timestamp_seconds", name="test-failing-pass")
    runs = _value("agenttel_background_pass_seconds_count", name="test-failing-pass")

    with pytest.raises(RuntimeError), prometheus.background_pass("test-failing-pass"):
        raise RuntimeError("pass failed")

    assert _value("agenttel_background_pass_last_success_timestamp_seconds", name="test-failing-pass") == last
    assert _value("agenttel_background_pass_seconds_count", name="test-failing-pass") == runs


def test_workers_sharing_a_directory_are_added_up(tmp_path):
    """Compose runs several uvicorn workers per container; /metrics must sum them."""
    env = {**os.environ, "PROMETHEUS_MULTIPROC_DIR": str(tmp_path)}
    worker = textwrap.dedent("""
        from agenttel_server.platform import prometheus
        prometheus.INGEST_SPANS.labels("accepted").inc(5)
        prometheus.INGEST_IN_FLIGHT.inc()
        prometheus.PASS_LAST_SUCCESS.labels("derive").set({stamp})
    """)
    for stamp in (100, 200):
        subprocess.run([sys.executable, "-c", worker.format(stamp=stamp)], env=env, check=True)
    render = textwrap.dedent("""
        import sys
        from agenttel_server.platform import prometheus
        sys.stdout.write(prometheus.render()[0].decode())
    """)
    text = subprocess.run(
        [sys.executable, "-c", render], env=env, check=True, capture_output=True, text=True,
    ).stdout

    samples = {
        (s.name, tuple(sorted(s.labels.items()))): s.value
        for family in text_string_to_metric_families(text) for s in family.samples
    }
    assert samples[("agenttel_ingest_spans_total", (("outcome", "accepted"),))] == 10
    assert samples[("agenttel_ingest_in_flight", ())] == 2  # neither worker was marked dead
    assert samples[("agenttel_background_pass_last_success_timestamp_seconds", (("name", "derive"),))] == 200


async def test_ingest_requests_are_timed(client: AsyncClient, memory_telemetry_store):
    before = _value("agenttel_ingest_request_seconds_count", route="/v1/traces")
    assert (await client.post("/v1/traces", json=_otlp("prom-timed", time.time_ns()))).status_code == 200
    assert _value("agenttel_ingest_request_seconds_count", route="/v1/traces") == before + 1
