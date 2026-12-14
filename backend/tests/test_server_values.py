"""Server-computed values first, SDK values second, and what that changes downstream."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Operation
from agenttel_server.platform.telemetry.query import query_engine
from agenttel_server.platform.telemetry.server_values import (
    operation_figure,
    prefer_server,
    server_first,
    with_server_values,
)

SDK_METRICS = {  # what an AgentTel-SDK span writes (baseline attributes)
    "error_rate": 0.002,
    "baseline_error_rate": 0.002,
    "latency_p99_ms": 180.0,
    "baseline_latency_p99_ms": 180.0,
    "throughput_rpm": 600.0,
}
SERVER_METRICS = {  # what the streaming pipeline writes for a plain OTel app
    "computed_error_rate": 0.02,
    "computed_baseline_error_rate": 0.004,
    "computed_latency_p99_ms": 420.0,
    "computed_baseline_latency_p99_ms": 300.0,
    "throughput_rpm": 600.0,
}


# --- the helper ----------------------------------------------------------------


@pytest.mark.parametrize(("metrics", "name", "expected"), [
    ({"computed_error_rate": 0.02, "error_rate": 0.001}, "error_rate", 0.02),
    ({"error_rate": 0.001}, "error_rate", 0.001),
    ({"computed_error_rate": 0.0, "error_rate": 0.05}, "error_rate", 0.0),  # zero errors is real
    ({"computed_latency_p99_ms": 0.0, "latency_p99_ms": 90.0}, "latency_p99_ms", 90.0),  # 0 = no data
    ({"computed_latency_p99_ms": 400.0, "latency_p99_ms": 90.0}, "latency_p99_ms", 400.0),
    ({"computed_latency_p50_ms": 35.0, "latency_p50_ms": 0.0}, "latency_p50_ms", 35.0),
    ({"computed_latency_p50_ms": 0.0, "latency_p50_ms": 12.0}, "latency_p50_ms", 12.0),  # 0 = no data
    ({"computed_baseline_error_rate": 0.003, "baseline_error_rate": 0.01}, "baseline_error_rate", 0.003),
    ({"throughput_rpm": 5.0}, "throughput_rpm", 5.0),  # no server version: plain lookup
    ({}, "error_rate", 0.0),
    (None, "error_rate", 0.0),
])
def test_prefer_server(metrics, name, expected):
    assert prefer_server(metrics, name) == pytest.approx(expected)


@pytest.mark.parametrize(("metrics", "name", "expected"), [
    ({"computed_latency_p99_ms": 420.0, "latency_p99_ms": 90.0}, "latency_p99_ms", 420.0),
    ({"computed_latency_p99_ms": 0.0, "latency_p99_ms": 90.0}, "latency_p99_ms", 90.0),
    ({"computed_latency_p99_ms": 0.0}, "latency_p99_ms", None),  # an empty window: no figure, not 0 ms
    ({"latency_p99_ms": 0.0}, "latency_p99_ms", None),  # nor a 0 from the SDK
    ({"computed_latency_p95_ms": 300.0, "latency_p95_ms": 80.0}, "latency_p95_ms", 300.0),
    ({"computed_error_rate": 0.0}, "error_rate", 0.0),  # zero errors is a figure
    ({"computed_throughput_rpm": 12.0, "throughput_rpm": 600.0}, "throughput_rpm", 12.0),
    ({"computed_error_rate": 0.02}, "latency_p99_ms", None),
    ({}, "latency_p99_ms", None),
    (None, "latency_p99_ms", None),
])
def test_server_first_says_when_there_is_no_figure(metrics, name, expected):
    assert server_first(metrics, name) == (pytest.approx(expected) if expected is not None else None)


def test_operation_figure_reads_a_stored_0_as_none():
    now = datetime.now(timezone.utc)
    assert operation_figure(Operation(name="op", service_name="svc", last_seen=now), "latency_p99_ms") is None
    measured = Operation(name="op", service_name="svc", latency_p99_ms=180.0, error_rate=0.0, last_seen=now)
    assert operation_figure(measured, "latency_p99_ms") == pytest.approx(180.0)
    assert operation_figure(measured, "error_rate") == 0.0


def test_with_server_values_overlays_plain_names_only():
    resolved = with_server_values({**SDK_METRICS, "computed_error_rate": 0.05, "computed_latency_p99_ms": 0.0})
    assert resolved["error_rate"] == 0.05
    assert resolved["latency_p99_ms"] == 180.0  # computed 0 ignored
    assert resolved["baseline_error_rate"] == 0.002
    assert resolved["computed_error_rate"] == 0.05  # originals kept
    assert with_server_values(None) is None


# --- budgets -------------------------------------------------------------------


# --- what the SLO agent sees -----------------------------------------------------


async def test_query_engine_hands_agents_server_values():
    await storage.record_metrics("svc-sv", "op-sv", SERVER_METRICS)
    metrics = await query_engine.get_operation_metrics("svc-sv", "op-sv")
    assert metrics["error_rate"] == pytest.approx(0.02)
    assert metrics["baseline_error_rate"] == pytest.approx(0.004)
    assert metrics["latency_p99_ms"] == pytest.approx(420.0)


async def test_operations_show_the_computed_p50():
    """Plain OTel apps never send an SDK p50, so the page read 0 ms for every operation."""
    now = datetime.now(timezone.utc)
    await storage.save_operation(Operation(name="op-p50", service_name="svc-p50", last_seen=now))
    await storage.record_metrics("svc-p50", "op-p50", {
        "computed_latency_p50_ms": 35.0,
        "computed_latency_p99_ms": 420.0,
    })
    [operation] = await storage.get_operations("svc-p50")
    assert operation.latency_p50_ms == pytest.approx(35.0)
    assert operation.latency_p99_ms == pytest.approx(420.0)


def _proposals(metrics: dict) -> list[dict]:
    entry = {"service": "svc", "operation": "op", "tier": "standard", **metrics}
    return SloAgent()._heuristic_proposals([entry])


def test_sdk_only_proposals_are_unchanged():
    """The overlay is a no-op without server data, so heuristics see the input they get without it."""
    assert _proposals(with_server_values(SDK_METRICS)) == _proposals(SDK_METRICS)


def test_plain_otel_proposals_come_from_computed_values():
    proposals = _proposals(with_server_values(SERVER_METRICS))
    by_type = {p["type"]: p for p in proposals}
    # Anchored on the computed baselines (0.4% errors, 300 ms), not the current 2% / 420 ms
    assert by_type["availability"]["baseline"] == pytest.approx(1 - 0.004)
    assert 0.99 < by_type["availability"]["target"] < 0.998
    assert by_type["latency"]["baseline"] == pytest.approx(300.0)
