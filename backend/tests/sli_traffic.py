"""Writing traffic into the in-memory telemetry store for SLO tests.

    await write_traffic(store, "checkout", "POST /pay", requests=1000, errors=5)

Each call writes two weighted spans at ``at`` (default: a minute ago), one
for the successful requests and one for the errors, so a test can describe
an hour or a month of traffic in a few spans.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from agenttel_server.models.telemetry_store import SpanRecord
from agenttel_server.platform.context import get_tenant_id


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
