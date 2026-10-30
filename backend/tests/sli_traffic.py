"""Writing traffic into the in-memory telemetry store for SLO tests.

    await write_traffic(store, "checkout", "POST /pay", requests=1000, errors=5)
    await seed_operation(); slo = await save_slo(SloType.LATENCY, 300.0)

Each call writes two weighted spans at ``at`` (default: a minute ago), one
for the successful requests and one for the errors, so a test can describe
an hour or a month of traffic in a few spans.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from agenttel_server.data.storage import storage
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.models.telemetry_store import SpanRecord
from agenttel_server.platform.context import get_tenant_id

SERVICE, OPERATION = "checkout", "POST /pay"


def _span(service: str, operation: str, end: datetime, latency_ms: float, *, error: bool, weight: float) -> SpanRecord:
    return SpanRecord(
        trace_id=uuid.uuid4().hex,
        span_id=uuid.uuid4().hex[:16],
        parent_span_id="",
        service_name=service,
        operation_name=operation,
        start_time=end - timedelta(milliseconds=latency_ms),
        end_time=end,
        duration_ms=latency_ms,
        status_code=2 if error else 1,
        is_error=error,
        sample_weight=weight,
        attributes={},
        resource_attributes={},
    )


async def write_traffic(
    store,
    service: str,
    operation: str,
    *,
    requests: float,
    errors: float = 0,
    latency_ms: float = 100.0,
    at: datetime | None = None,
    tenant_id: str | None = None,
) -> None:
    """``requests`` requests (``errors`` of them failed) served at ``at``."""
    at = at or datetime.now(timezone.utc) - timedelta(minutes=1)
    spans = []
    if requests - errors > 0:
        spans.append(_span(service, operation, at, latency_ms, error=False, weight=requests - errors))
    if errors > 0:
        spans.append(_span(service, operation, at, latency_ms, error=True, weight=errors))
    await store.write_spans(tenant_id or get_tenant_id(), spans)


async def write_history(store, service: str = SERVICE, operation: str = OPERATION) -> None:
    """Long past traffic for an operation, with too little weight to change any figure: its
    budgets are past warming up and its burn rows are covered, which go by its first request."""
    await write_traffic(store, service, operation, requests=1e-6, at=datetime.now(timezone.utc) - timedelta(days=5))


async def seed_operation(service: str = SERVICE, operation: str = OPERATION, *, history: bool = True) -> None:
    """A discovered service and operation with a history, so the SLO agent's observe() has work.

    The service was first seen a month ago and the operation has days of traffic, so its
    budgets are past warming up (#199). ``history=False`` leaves out the traffic, for a test
    that counts the hours behind an operation's numbers itself.
    """
    from agenttel_server.platform.telemetry_store import telemetry_store

    now = datetime.now(timezone.utc)
    if history:
        await write_history(telemetry_store, service, operation)
    await storage.save_service(Service(name=service, tier="critical", first_seen=now - timedelta(days=30), last_seen=now))
    await storage.save_operation(Operation(name=operation, service_name=service, last_seen=now))
    await storage.record_metrics(service, operation, {"error_rate": 0.001, "latency_p99_ms": 100.0, "throughput_rpm": 600.0})


async def save_slo(slo_type: SloType, target: float, service: str = SERVICE, operation: str = OPERATION) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{service}-{slo_type.value}", service_name=service,
        operation_name=operation, slo_type=slo_type, target=target,
    )
    await storage.save_slo(slo)
    return slo


def restarted(agent):
    """A new agent object, as after a restart: it shares only what's in Postgres."""
    fresh = type(agent)()
    fresh.status, fresh.config = agent.status, agent.config
    return fresh
