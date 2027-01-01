"""PayFlow FinTech demo — AgentTel-enriched telemetry for agent testing.

Generates a realistic 7-service FinTech startup topology with 21 operations,
5 infrastructure dependencies, and 24 hours of time-series data.  Every data
point is AgentTel spans that flow through the ingestion pipeline, proving
service discovery, dependency mapping, baseline computation, and time-series
recording end-to-end. A point's spans stand for its requests by their sampling
weight (``SampleRate``), as a sampled app's do, so the request rates, error rates
and SLO counts read from them are the point's (``_build_spans``).

Injection functions simulate specific failure modes: errors, slow dependencies,
budget burn and traffic spikes.
"""

from __future__ import annotations

import contextlib
import logging
import math
import random
from datetime import datetime, timedelta, timezone

from agenttel_server.data.ingestion import telemetry_ingestion
from agenttel_server.data.storage import storage
from agenttel_server.platform.context import get_tenant_id

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# PayFlow topology — services
# ---------------------------------------------------------------------------

PAYFLOW_SERVICES: dict[str, dict] = {
    "web-gateway": {
        "tier": "critical",
        "metadata": {"team": "frontend", "repo": "web-gateway", "owner": "alice@example.com"},
        "dependencies": {
            "redis-cluster": {"latency_ms": 0.9, "error_rate": 0.00005},
        },
    },
    "auth-service": {
        "tier": "critical",
        "metadata": {"team": "identity", "repo": "auth-service", "owner": "bob@example.com"},
        "dependencies": {
            "postgres-primary": {"latency_ms": 4.5, "error_rate": 0.0001},
            "redis-cluster": {"latency_ms": 0.9, "error_rate": 0.00005},
        },
    },
    "payment-engine": {
        "tier": "critical",
        "metadata": {"team": "payments", "repo": "payment-engine", "owner": "carol@example.com"},
        "dependencies": {
            "postgres-primary": {"latency_ms": 4.5, "error_rate": 0.0001},
            "kafka": {"latency_ms": 3.2, "error_rate": 0.0002},
            "stripe-api": {"latency_ms": 210.0, "error_rate": 0.002},
        },
    },
    "ledger-service": {
        "tier": "critical",
        "metadata": {"team": "payments", "repo": "ledger-service", "owner": "carol@example.com"},
        "dependencies": {
            "postgres-primary": {"latency_ms": 4.5, "error_rate": 0.0001},
            "kafka": {"latency_ms": 3.2, "error_rate": 0.0002},
        },
    },
    "notification-svc": {
        "tier": "standard",
        "metadata": {"team": "comms", "repo": "notification-svc", "owner": "dave@example.com"},
        "dependencies": {
            "kafka": {"latency_ms": 3.2, "error_rate": 0.0002},
            "sendgrid-api": {"latency_ms": 180.0, "error_rate": 0.003},
        },
    },
    "merchant-portal": {
        "tier": "standard",
        "metadata": {"team": "merchants", "repo": "merchant-portal", "owner": "eve@example.com"},
        "dependencies": {
            "postgres-primary": {"latency_ms": 4.5, "error_rate": 0.0001},
        },
    },
    "analytics-pipeline": {
        "tier": "background",
        "metadata": {"team": "data", "repo": "analytics-pipeline", "owner": "frank@example.com"},
        "dependencies": {
            "kafka": {"latency_ms": 3.2, "error_rate": 0.0002},
        },
    },
}

# ---------------------------------------------------------------------------
# PayFlow topology — operations per service
# ---------------------------------------------------------------------------

PAYFLOW_OPERATIONS: dict[str, list[dict]] = {
    "web-gateway": [
        {"name": "GET /", "latency_p50_ms": 8.0, "latency_p99_ms": 35.0, "error_rate": 0.0002, "throughput_rpm": 3500.0},
        {"name": "POST /api/auth/login", "latency_p50_ms": 45.0, "latency_p99_ms": 180.0, "error_rate": 0.003, "throughput_rpm": 800.0},
        {"name": "POST /api/payments", "latency_p50_ms": 150.0, "latency_p99_ms": 450.0, "error_rate": 0.001, "throughput_rpm": 1200.0},
        {"name": "GET /api/merchants/dashboard", "latency_p50_ms": 65.0, "latency_p99_ms": 250.0, "error_rate": 0.0005, "throughput_rpm": 600.0},
    ],
    "auth-service": [
        {"name": "POST /auth/login", "latency_p50_ms": 40.0, "latency_p99_ms": 160.0, "error_rate": 0.002, "throughput_rpm": 800.0},
        {"name": "POST /auth/refresh", "latency_p50_ms": 12.0, "latency_p99_ms": 55.0, "error_rate": 0.0001, "throughput_rpm": 2000.0},
        {"name": "GET /auth/verify", "latency_p50_ms": 5.0, "latency_p99_ms": 20.0, "error_rate": 0.0001, "throughput_rpm": 8000.0},
    ],
    "payment-engine": [
        {"name": "POST /payments/process", "latency_p50_ms": 120.0, "latency_p99_ms": 340.0, "error_rate": 0.0008, "throughput_rpm": 1200.0},
        {"name": "GET /payments/{id}", "latency_p50_ms": 18.0, "latency_p99_ms": 65.0, "error_rate": 0.0003, "throughput_rpm": 2500.0},
        {"name": "POST /payments/refund", "latency_p50_ms": 95.0, "latency_p99_ms": 280.0, "error_rate": 0.0012, "throughput_rpm": 150.0},
        {"name": "POST /payments/batch", "latency_p50_ms": 450.0, "latency_p99_ms": 1200.0, "error_rate": 0.003, "throughput_rpm": 50.0},
    ],
    "ledger-service": [
        {"name": "POST /ledger/entries", "latency_p50_ms": 25.0, "latency_p99_ms": 90.0, "error_rate": 0.0002, "throughput_rpm": 1200.0},
        {"name": "GET /ledger/balance/{account_id}", "latency_p50_ms": 15.0, "latency_p99_ms": 55.0, "error_rate": 0.0001, "throughput_rpm": 3000.0},
        {"name": "POST /ledger/reconcile", "latency_p50_ms": 800.0, "latency_p99_ms": 2500.0, "error_rate": 0.005, "throughput_rpm": 10.0},
    ],
    "notification-svc": [
        {"name": "POST /notifications/send", "latency_p50_ms": 35.0, "latency_p99_ms": 150.0, "error_rate": 0.001, "throughput_rpm": 500.0},
        {"name": "GET /notifications/status/{id}", "latency_p50_ms": 8.0, "latency_p99_ms": 30.0, "error_rate": 0.0001, "throughput_rpm": 1000.0},
    ],
    "merchant-portal": [
        {"name": "POST /merchants/onboard", "latency_p50_ms": 200.0, "latency_p99_ms": 600.0, "error_rate": 0.002, "throughput_rpm": 20.0},
        {"name": "GET /merchants/{id}/analytics", "latency_p50_ms": 80.0, "latency_p99_ms": 300.0, "error_rate": 0.001, "throughput_rpm": 400.0},
        {"name": "GET /merchants/{id}/transactions", "latency_p50_ms": 40.0, "latency_p99_ms": 150.0, "error_rate": 0.0005, "throughput_rpm": 800.0},
    ],
    "analytics-pipeline": [
        {"name": "POST /events/ingest", "latency_p50_ms": 15.0, "latency_p99_ms": 60.0, "error_rate": 0.0001, "throughput_rpm": 5000.0},
        {"name": "POST /events/aggregate", "latency_p50_ms": 500.0, "latency_p99_ms": 1800.0, "error_rate": 0.003, "throughput_rpm": 30.0},
    ],
}

# ---------------------------------------------------------------------------
# Diurnal traffic curve (hourly multiplier, 0–23)
# ---------------------------------------------------------------------------

DIURNAL_CURVE = [
    0.30, 0.25, 0.22, 0.20, 0.22, 0.30,  # 00–05: night
    0.50, 0.70, 0.85, 0.95, 1.00, 1.00,  # 06–11: morning ramp
    1.00, 1.10, 1.20, 1.15, 1.10, 1.00,  # 12–17: afternoon peak
    0.90, 0.80, 0.65, 0.50, 0.40, 0.35,  # 18–23: evening decline
]

# ---------------------------------------------------------------------------
# Injection overrides: the metrics each injected failure sets
# ---------------------------------------------------------------------------

# Stripe timeout: errors and p99 latency far above their baselines
_STRIPE_TIMEOUT_OVERRIDES: dict[tuple[str, str], dict[str, float]] = {
    ("payment-engine", "POST /payments/process"): {
        "latency_p50_ms": 850.0, "latency_p99_ms": 2500.0,
        "error_rate": 0.08, "throughput_rpm": 400.0,
    },
    ("payment-engine", "POST /payments/refund"): {
        "latency_p50_ms": 400.0, "latency_p99_ms": 1200.0,
        "error_rate": 0.04, "throughput_rpm": 50.0,
    },
    ("web-gateway", "POST /api/payments"): {
        "latency_p50_ms": 900.0, "latency_p99_ms": 2800.0,
        "error_rate": 0.06, "throughput_rpm": 800.0,
    },
}
_STRIPE_TIMEOUT_DEP_OVERRIDES: dict[str, dict[str, float]] = {
    "stripe-api": {"latency_ms": 1200.0, "error_rate": 0.30},
}

# Dependency degradation: moderate, sustained
_DEP_DEGRADATION_OVERRIDES: dict[tuple[str, str], dict[str, float]] = {
    ("payment-engine", "POST /payments/process"): {
        "latency_p50_ms": 350.0, "latency_p99_ms": 900.0,
        "error_rate": 0.008, "throughput_rpm": 900.0,
    },
    ("payment-engine", "POST /payments/refund"): {
        "latency_p50_ms": 200.0, "latency_p99_ms": 600.0,
        "error_rate": 0.005, "throughput_rpm": 100.0,
    },
}
_DEP_DEGRADATION_DEP_OVERRIDES: dict[str, dict[str, float]] = {
    "stripe-api": {"latency_ms": 1200.0, "error_rate": 0.30},
}

# Error Budget Agent: sustained burn at 5x (threshold is 2x)
_BUDGET_BURN_OVERRIDES: dict[tuple[str, str], dict[str, float]] = {
    ("payment-engine", "POST /payments/process"): {
        "latency_p50_ms": 130.0, "latency_p99_ms": 380.0,
        "error_rate": 0.005, "throughput_rpm": 1200.0,
    },
}

# Traffic spike: about 3x the usual traffic, with p99 latency up
_TRAFFIC_SPIKE_OVERRIDES: dict[tuple[str, str], dict[str, float]] = {
    ("web-gateway", "GET /"): {
        "latency_p50_ms": 20.0, "latency_p99_ms": 85.0,
        "error_rate": 0.0008, "throughput_rpm": 10500.0,
    },
    ("web-gateway", "POST /api/auth/login"): {
        "latency_p50_ms": 110.0, "latency_p99_ms": 420.0,
        "error_rate": 0.008, "throughput_rpm": 2400.0,
    },
    ("web-gateway", "POST /api/payments"): {
        "latency_p50_ms": 380.0, "latency_p99_ms": 1100.0,
        "error_rate": 0.004, "throughput_rpm": 3600.0,
    },
    ("web-gateway", "GET /api/merchants/dashboard"): {
        "latency_p50_ms": 165.0, "latency_p99_ms": 600.0,
        "error_rate": 0.002, "throughput_rpm": 1800.0,
    },
}

_FAILURE_MAP: dict[str, tuple[dict, dict | None]] = {
    "stripe_timeout": (_STRIPE_TIMEOUT_OVERRIDES, _STRIPE_TIMEOUT_DEP_OVERRIDES),
    "dependency_degradation": (_DEP_DEGRADATION_OVERRIDES, _DEP_DEGRADATION_DEP_OVERRIDES),
    "budget_burn": (_BUDGET_BURN_OVERRIDES, None),
    "traffic_spike": (_TRAFFIC_SPIKE_OVERRIDES, None),
}

VALID_FAILURE_TYPES = list(_FAILURE_MAP.keys())


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _diurnal_multiplier(hour: int) -> float:
    """Traffic multiplier for the given hour of day (0–23)."""
    return DIURNAL_CURVE[hour % 24]


def _jitter(value: float, pct: float = 0.10) -> float:
    """Apply random jitter of ±pct to a value."""
    return value * random.uniform(1.0 - pct, 1.0 + pct)


def _correlated_point(baseline: dict, traffic_mult: float) -> dict[str, float]:
    """Produce a single data point with traffic-correlated variation.

    Higher traffic slightly increases latency (P99 more sensitive than P50)
    and marginally raises error rate.
    """
    return {
        "throughput_rpm": max(0.0, _jitter(baseline["throughput_rpm"] * traffic_mult)),
        "latency_p50_ms": max(0.1, _jitter(baseline["latency_p50_ms"] * (1.0 + 0.05 * (traffic_mult - 1.0)))),
        "latency_p99_ms": max(0.1, _jitter(baseline["latency_p99_ms"] * (1.0 + 0.15 * (traffic_mult - 1.0)))),
        "error_rate": max(0.0, _jitter(baseline["error_rate"] * (1.0 + 0.03 * (traffic_mult - 1.0)))),
    }


def _build_span(
    service_name: str,
    svc_config: dict,
    op: dict,
    point: dict[str, float],
    recorded_at: str,
    status_code: int,
) -> dict:
    """Build an AgentTel-enriched span dict."""
    attrs: dict[str, object] = {
        "agenttel.topology.tier": svc_config["tier"],
        # Baselines from AgentTel SDK (constant — what the SDK pre-computed)
        "agenttel.baseline.latency_p50_ms": op["latency_p50_ms"],
        "agenttel.baseline.latency_p99_ms": op["latency_p99_ms"],
        "agenttel.baseline.error_rate": op["error_rate"],
        "agenttel.baseline.throughput_rps": op["throughput_rpm"] / 60.0,
    }

    # Dependency enrichment
    deps = svc_config.get("dependencies", {})
    if deps:
        attrs["agenttel.topology.dependencies"] = ",".join(deps)
        for target, dep_metrics in deps.items():
            attrs[f"agenttel.dependency.{target}.latency_ms"] = dep_metrics["latency_ms"]
            attrs[f"agenttel.dependency.{target}.error_rate"] = dep_metrics["error_rate"]

    return {
        "service_name": service_name,
        "operation_name": op["name"],
        "duration_ms": point["latency_p50_ms"],
        "status_code": status_code,
        "recorded_at": recorded_at,
        "attributes": attrs,
    }


def _requests(expected: float) -> int:
    """A whole number of requests whose mean is ``expected``: its floor, and one more with the chance of
    its fraction, so a quiet operation's few requests a point still add up to its rate."""
    whole = math.floor(expected)
    return whole + (1 if random.random() < expected - whole else 0)


def _build_spans(
    service_name: str,
    svc_config: dict,
    op: dict,
    point: dict[str, float],
    recorded_at: str,
    *,
    minutes: float,
) -> list[dict]:
    """A point's requests over ``minutes`` as spans that stand for them by their sampling weight
    (``SampleRate``): one for those that succeeded and one for those that failed, each only when it
    has any. The pipeline counts a span as the requests it stands for, so the rate, error rate and
    SLO counts read from these are the point's, as a sampled app's are its own."""
    requests = _requests(point["throughput_rpm"] * minutes)
    failed = min(_requests(requests * point["error_rate"]), requests)
    spans = []
    for status_code, count in ((200, requests - failed), (500, failed)):
        if count >= 1:
            span = _build_span(service_name, svc_config, op, point, recorded_at, status_code)
            span["attributes"]["SampleRate"] = count
            spans.append(span)
    return spans


# ---------------------------------------------------------------------------
# Seed
# ---------------------------------------------------------------------------

async def seed_demo_data(hours: int = 24, resolution_minutes: int = 5) -> dict[str, object]:
    """Seed the PayFlow FinTech topology with AgentTel telemetry.

    Creates 7 services, 21 operations, 5 infrastructure dependencies, and
    ``hours`` of time-series data at ``resolution_minutes`` intervals.
    All data flows through the AgentTel ingestion pipeline.

    No SLOs are created — the SLO Agent should discover and propose them.
    """
    await reset_demo()

    num_buckets = (hours * 60) // resolution_minutes
    now = datetime.now(timezone.utc)
    start = now - timedelta(hours=hours)

    total_services = 0
    total_operations = 0
    total_spans = 0

    for svc_name, svc_config in PAYFLOW_SERVICES.items():
        ops = PAYFLOW_OPERATIONS[svc_name]
        total_services += 1
        total_operations += len(ops)

        # Build all spans for this service across all time buckets
        batch: list[dict] = []
        for bucket_idx in range(num_buckets):
            ts = start + timedelta(minutes=bucket_idx * resolution_minutes)
            traffic_mult = _diurnal_multiplier(ts.hour)
            recorded_at = ts.isoformat()

            for op in ops:
                point = _correlated_point(op, traffic_mult)
                batch.extend(_build_spans(svc_name, svc_config, op, point, recorded_at, minutes=resolution_minutes))

        # Ingest the full batch through AgentTel pipeline
        ingested = await telemetry_ingestion.ingest_spans_batch(batch)
        total_spans += ingested

        # Set operation rows with baseline values for query_engine.get_operations()
        for op in ops:
            from agenttel_server.models.service import Operation
            op_model = Operation(
                name=op["name"],
                service_name=svc_name,
                latency_p50_ms=op["latency_p50_ms"],
                latency_p99_ms=op["latency_p99_ms"],
                error_rate=op["error_rate"],
                throughput_rpm=op["throughput_rpm"],
                last_seen=now,
            )
            await storage.save_operation(op_model)

    # Seed connected traces for trace waterfall analysis
    trace_count = await _seed_traces()
    total_spans += trace_count

    logger.info(
        "PayFlow demo seeded: %d services, %d operations, %d spans ingested (%d trace spans)",
        total_services, total_operations, total_spans, trace_count,
    )

    return {
        "services": list(PAYFLOW_SERVICES.keys()),
        "service_count": total_services,
        "operation_count": total_operations,
        "spans_ingested": total_spans,
        "timeseries_hours": hours,
        "resolution_minutes": resolution_minutes,
    }


# ---------------------------------------------------------------------------
# Trace hierarchy seeding
# ---------------------------------------------------------------------------

async def _seed_traces() -> int:
    """Seed connected traces with parent-child span relationships.

    Generates realistic request traces through the PayFlow service graph:
    web-gateway -> card-service -> payment-engine -> stripe-api / postgres-primary
    """
    import uuid

    now = datetime.now(timezone.utc)
    traces: list[dict] = []

    for _i in range(20):
        trace_id = str(uuid.uuid4())
        base_time = now - timedelta(minutes=random.randint(1, 60))

        # Root span: web-gateway
        root_span_id = str(uuid.uuid4())
        root_duration = 500 + random.randint(0, 300)
        traces.append({
            "span_id": root_span_id,
            "trace_id": trace_id,
            "parent_span_id": None,
            "service_name": "web-gateway",
            "operation_name": "POST /api/payments",
            "span_kind": "server",
            "duration_ms": root_duration,
            "status_code": 200,
            "start_time": base_time.isoformat(),
            "end_time": (base_time + timedelta(milliseconds=root_duration)).isoformat(),
            "recorded_at": base_time.isoformat(),
            "attributes": {
                "agenttel.topology.tier": "critical",
                "agenttel.baseline.latency_p99_ms": 450.0,
            },
        })

        # Child span: payment-engine (the bottleneck)
        payment_span_id = str(uuid.uuid4())
        payment_duration = 400 + random.randint(0, 150)
        payment_status = 200 if random.random() > 0.1 else 500
        traces.append({
            "span_id": payment_span_id,
            "trace_id": trace_id,
            "parent_span_id": root_span_id,
            "service_name": "payment-engine",
            "operation_name": "POST /payments/process",
            "span_kind": "server",
            "duration_ms": payment_duration,
            "status_code": payment_status,
            "start_time": (base_time + timedelta(milliseconds=10)).isoformat(),
            "end_time": (base_time + timedelta(milliseconds=10 + payment_duration)).isoformat(),
            "recorded_at": base_time.isoformat(),
            "attributes": {
                "agenttel.topology.tier": "critical",
                "agenttel.baseline.latency_p99_ms": 340.0,
            },
        })

        # Grandchild span: stripe-api (external call)
        stripe_duration = 350 + random.randint(0, 100)
        traces.append({
            "span_id": str(uuid.uuid4()),
            "trace_id": trace_id,
            "parent_span_id": payment_span_id,
            "service_name": "stripe-api",
            "operation_name": "POST /v1/charges",
            "span_kind": "client",
            "duration_ms": stripe_duration,
            "status_code": payment_status,
            "start_time": (base_time + timedelta(milliseconds=20)).isoformat(),
            "end_time": (base_time + timedelta(milliseconds=20 + stripe_duration)).isoformat(),
            "recorded_at": base_time.isoformat(),
            "attributes": {},
        })

        # Sibling span: postgres query (fast)
        pg_duration = 15 + random.randint(0, 10)
        traces.append({
            "span_id": str(uuid.uuid4()),
            "trace_id": trace_id,
            "parent_span_id": root_span_id,
            "service_name": "postgres-primary",
            "operation_name": "SELECT payments",
            "span_kind": "client",
            "duration_ms": pg_duration,
            "status_code": 200,
            "start_time": (base_time + timedelta(milliseconds=15)).isoformat(),
            "end_time": (base_time + timedelta(milliseconds=15 + pg_duration)).isoformat(),
            "recorded_at": base_time.isoformat(),
            "attributes": {},
        })

    # Ingest through the ingestion pipeline (handles span storage + ID mapping)
    ingested = await telemetry_ingestion.ingest_spans_batch(traces)
    logger.info("Seeded %d trace spans across 20 traces", ingested)
    return ingested


# ---------------------------------------------------------------------------
# Failure injection
# ---------------------------------------------------------------------------

async def _inject_with_ramp(
    op_overrides: dict[tuple[str, str], dict[str, float]],
    dep_overrides: dict[str, dict[str, float]] | None = None,
    ramp_minutes: int = 10,
    ramp_steps: int = 10,
) -> dict[str, object]:
    """Inject degraded AgentTel spans with a gradual ramp-up.

    1. Writes ``ramp_steps`` points' spans per affected operation showing gradual
       degradation from baseline → target over ``ramp_minutes``, each standing for its
       requests (``_build_spans``), so the request rate shows the ramp.
    2. Updates current operation metrics and the metrics snapshot table.
    3. Updates dependency metrics if dep_overrides provided.
    4. Baselines in span attributes are NEVER changed — agents compare
       current metrics vs. ``agenttel.baseline.*``.
    """
    now = datetime.now(timezone.utc)
    affected: list[str] = []
    ramp_spans: list[dict] = []

    for (svc_name, op_name), target_metrics in op_overrides.items():
        svc_config = PAYFLOW_SERVICES[svc_name]
        # Find the baseline for this operation
        baseline = next(
            (op for op in PAYFLOW_OPERATIONS[svc_name] if op["name"] == op_name),
            None,
        )
        if baseline is None:
            continue

        for step in range(ramp_steps):
            t = now - timedelta(minutes=ramp_minutes) + timedelta(
                minutes=step * (ramp_minutes / ramp_steps)
            )
            alpha = step / max(ramp_steps - 1, 1)  # 0.0 → 1.0

            # Interpolate from baseline to target
            point: dict[str, float] = {}
            for metric_key in ("latency_p50_ms", "latency_p99_ms", "error_rate", "throughput_rpm"):
                base_val = baseline[metric_key]
                target_val = target_metrics[metric_key]
                point[metric_key] = base_val + alpha * (target_val - base_val)

            ramp_spans.extend(
                _build_spans(svc_name, svc_config, baseline, point, t.isoformat(), minutes=ramp_minutes / ramp_steps),
            )

        affected.append(f"{svc_name}/{op_name}")

    # Ingest ramp spans FIRST (they carry baseline attributes that
    # would overwrite current metrics), then set the final degraded state.
    if ramp_spans:
        await telemetry_ingestion.ingest_spans_batch(ramp_spans)

    # Now set the final "current" state to the injected values
    for (svc_name, op_name), target_metrics in op_overrides.items():
        from agenttel_server.models.service import Operation
        op_model = Operation(
            name=op_name,
            service_name=svc_name,
            latency_p50_ms=target_metrics["latency_p50_ms"],
            latency_p99_ms=target_metrics["latency_p99_ms"],
            error_rate=target_metrics["error_rate"],
            throughput_rpm=target_metrics["throughput_rpm"],
            last_seen=now,
        )
        await storage.save_operation(op_model)
        await storage.record_metrics(svc_name, op_name, target_metrics)

    # Update dependency metrics if provided
    if dep_overrides:
        for dep_target, dep_metrics in dep_overrides.items():
            # Find which services depend on this target
            for svc_name, svc_config in PAYFLOW_SERVICES.items():
                if dep_target in svc_config.get("dependencies", {}):
                    await storage.db.execute(
                        "UPDATE dependencies SET avg_latency_ms = ?, error_rate = ? "
                        "WHERE tenant_id = ? AND source = ? AND target = ?",
                        (dep_metrics["latency_ms"], dep_metrics["error_rate"],
                         get_tenant_id(), svc_name, dep_target),
                    )
            await storage.db.commit()

    return {
        "affected_operations": affected,
        "ramp_spans": len(ramp_spans),
        "injected_at": now.isoformat(),
    }


async def inject_failure(failure_type: str) -> dict[str, object]:
    """Inject a failure scenario with degraded AgentTel spans.

    Supported types:
      - "stripe_timeout": Stripe API timeouts cascade to callers
      - "dependency_degradation": Moderate dependency degradation
      - "budget_burn": Sustained error elevation that burns error budget
      - "traffic_spike": 3x traffic surge
    """
    entry = _FAILURE_MAP.get(failure_type)
    if entry is None:
        return {"error": f"Unknown failure type: {failure_type}", "valid": VALID_FAILURE_TYPES}

    op_overrides, dep_overrides = entry
    result = await _inject_with_ramp(op_overrides, dep_overrides)

    logger.warning(
        "Failure injected: %s → %s",
        failure_type,
        result["affected_operations"],
    )

    return {"failure_type": failure_type, **result}


# ---------------------------------------------------------------------------
# Clear / Reset
# ---------------------------------------------------------------------------

async def clear_failure() -> dict[str, object]:
    """Restore all operations to healthy baselines via AgentTel spans."""
    now = datetime.now(timezone.utc)
    restored: list[str] = []

    for svc_name, ops in PAYFLOW_OPERATIONS.items():
        svc_config = PAYFLOW_SERVICES[svc_name]
        for op in ops:
            # Restore operation row to baseline
            from agenttel_server.models.service import Operation
            op_model = Operation(
                name=op["name"],
                service_name=svc_name,
                latency_p50_ms=op["latency_p50_ms"],
                latency_p99_ms=op["latency_p99_ms"],
                error_rate=op["error_rate"],
                throughput_rpm=op["throughput_rpm"],
                last_seen=now,
            )
            await storage.save_operation(op_model)

            # Restore metric snapshot (both current and baseline keys)
            metrics = {
                "latency_p50_ms": op["latency_p50_ms"],
                "latency_p99_ms": op["latency_p99_ms"],
                "error_rate": op["error_rate"],
                "throughput_rpm": op["throughput_rpm"],
                "baseline_error_rate": op["error_rate"],
                "baseline_latency_p99_ms": op["latency_p99_ms"],
            }
            await storage.record_metrics(svc_name, op["name"], metrics)
            restored.append(f"{svc_name}/{op['name']}")

    # Restore dependency baselines
    for svc_name, svc_config in PAYFLOW_SERVICES.items():
        for dep_target, dep_metrics in svc_config.get("dependencies", {}).items():
            await storage.db.execute(
                "UPDATE dependencies SET avg_latency_ms = ?, error_rate = ? "
                "WHERE tenant_id = ? AND source = ? AND target = ?",
                (dep_metrics["latency_ms"], dep_metrics["error_rate"],
                 get_tenant_id(), svc_name, dep_target),
            )
    await storage.db.commit()

    logger.info("Failure cleared — all operations restored to healthy baselines")
    return {"restored_operations": restored, "cleared_at": now.isoformat()}


async def reset_demo() -> dict[str, object]:
    """Full reset — wipe demo data for the CURRENT tenant only.

    Scoped by tenant_id so other tenants' data is never affected.
    Tables without a tenant_id column (e.g. slo_budgets) are cleared
    via FK cascade or by joining on the parent table's tenant scope.
    The audit log is never cleared: the reset itself is recorded there (api/demo.py).
    """
    tid = get_tenant_id()

    # Tables with tenant_id — delete only rows belonging to this tenant.
    # Order matters: children before parents to respect FK constraints.
    tenant_tables = [
        "incident_events", "incident_correlations", "incidents",
        "slo_proposals", "slos",
        "metrics", "metrics_timeseries", "metrics_rollups",
        "health_scores", "operations", "dependencies", "services",
        "approvals", "notification_history", "alert_history", "tasks",
    ]
    for table in tenant_tables:
        with contextlib.suppress(Exception):
            await storage.db.execute(
                f"DELETE FROM {table} WHERE tenant_id = $1", tid,  # noqa: S608
            )

    # slo_budgets has no tenant_id — delete via FK join on slos
    with contextlib.suppress(Exception):
        await storage.db.execute(
            "DELETE FROM slo_budgets WHERE slo_id NOT IN (SELECT id FROM slos)",
        )

    await storage.db.commit()

    logger.info("Demo reset — data wiped for tenant %s", tid)
    return {"reset": True, "tenant_id": tid, "tables_cleared": tenant_tables}
