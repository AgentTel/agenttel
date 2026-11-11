"""Query engine — provides query API for agents."""

from __future__ import annotations

import logging

from agenttel_server.data.storage import storage
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.telemetry_store import TraceQuery
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.telemetry.server_values import (
    operation_figure,
    prefer_server,
    server_first,
    with_server_values,
)
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.base import MAX_TRACES
from agenttel_server.platform.telemetry_store.traces import span_as_dict

logger = logging.getLogger(__name__)


class QueryEngine:
    """High-level query interface used by agents to ask questions about state."""

    async def list_services(self) -> list[Service]:
        return await storage.list_services()

    async def get_service(self, name: str) -> Service | None:
        return await storage.get_service(name)

    async def get_operations(self, service_name: str) -> list[Operation]:
        return await storage.get_operations(service_name)

    async def get_operation_metrics(
        self, service_name: str, operation_name: str
    ) -> dict[str, float] | None:
        return with_server_values(await storage.get_metrics(service_name, operation_name))

    async def get_service_health(self, service_name: str) -> dict[str, object]:
        """Aggregate health across all operations for a service.

        ``max_p99_ms`` is the highest of the operations' p99s as ``get_operations`` gives
        them (the server's figure, else the SDK's, else the last one stored), so it agrees
        with the operations listed beside it; None when none of them has one.
        """
        ops = await storage.get_operations(service_name)
        if not ops:
            return {"status": "unknown", "operations": 0}

        total_error = 0.0
        for op in ops:
            metrics = await storage.get_metrics(service_name, op.name)
            if metrics:
                total_error += prefer_server(metrics, "error_rate")
        p99s = [p99 for op in ops if (p99 := operation_figure(op, "latency_p99_ms")) is not None]
        max_p99 = max(p99s) if p99s else None

        avg_error = total_error / len(ops) if ops else 0

        if avg_error > 0.05:
            status = "degraded"
        elif avg_error > 0.01:
            status = "warning"
        else:
            status = "healthy"

        return {
            "status": status,
            "operations": len(ops),
            "avg_error_rate": round(avg_error, 4),
            "max_p99_ms": round(max_p99, 1) if max_p99 is not None else None,
        }

    async def get_trace_data(self, service: str, time_range=None) -> dict:
        """Get the slowest recent trace for a service, decomposed into spans.

        Returns: {"spans": [{"name": str, "duration_ms": float, "service": str,
                              "type": str, "parent_span_id": str | None}]}
        Returns empty dict if no traces found.
        """
        try:
            tenant_id = get_tenant_id()
            slow_traces = await telemetry_store.find_traces(tenant_id, TraceQuery(
                service_name=service, min_duration_ms=100.0, limit=MAX_TRACES,
            ))
            if not slow_traces:
                return {}

            slowest = max(slow_traces, key=lambda t: t.duration_ms)
            spans = [span_as_dict(s) for s in await telemetry_store.get_trace(tenant_id, slowest.trace_id)]

            return {
                "spans": [
                    {
                        "name": s.get("operation_name", "unknown"),
                        "duration_ms": s.get("duration_ms", 0),
                        "service": s.get("service_name", "unknown"),
                        "type": s.get("span_kind", "internal"),
                        "parent_span_id": s.get("parent_span_id"),
                        "start_time": s.get("start_time"),
                    }
                    for s in spans
                ]
            }
        except Exception:
            logger.debug("get_trace_data failed", exc_info=True)
            return {}


    async def get_dimensional_data(
        self, service: str, metric_name: str, dimension: str
    ) -> dict:
        """Slice a metric by a dimension for outlier detection (BubbleUp style).

        Finds outlier endpoints, versions, or regions driving an anomaly.

        Supported dimensions:
        - "endpoint" | "operation": group by operation, compute per-op metric
        - "version" | "region": reserved, returns empty until span attrs populated

        Returns: {"baseline": float, "values": [{"label", "value", "traffic_pct"}]}
                 or empty dict if data unavailable.
        """
        try:
            if dimension not in ("endpoint", "operation"):
                # Version/region require span.attributes that may not be populated.
                # Return empty rather than raising, so the caller carries on without it.
                return {}

            ops = await storage.get_operations(service)
            if not ops:
                return {}

            # Map requested metric_name → actual storage field
            field_map = {
                "latency_p99": "latency_p99_ms",
                "latency_p95": "latency_p95_ms",
                "latency_p50": "latency_p50_ms",
                "latency": "latency_p99_ms",
                "error_rate": "error_rate",
                "errors": "error_rate",
                "throughput": "throughput_rpm",
                "request_rate": "throughput_rpm",
            }
            storage_field = field_map.get(metric_name, metric_name)

            # Collect per-op metric value + traffic
            per_op: list[tuple[str, float, float]] = []  # (label, value, traffic)
            total_traffic = 0.0
            for op in ops:
                metrics = await storage.get_metrics(service, op.name)
                if not metrics:
                    continue
                # The server's figure first, as everywhere else: a plain OpenTelemetry app has no other
                value = server_first(metrics, storage_field)
                if value is None and storage_field not in field_map.values():
                    # A metric that isn't tracked: the operation's p99, else its error rate
                    value = server_first(metrics, "latency_p99_ms")
                    if value is None:
                        value = server_first(metrics, "error_rate")
                if value is None:
                    continue  # no figure: left out, never read as 0
                traffic = server_first(metrics, "throughput_rpm") or 1.0  # avoid zero weight
                per_op.append((op.name, float(value), float(traffic)))
                total_traffic += float(traffic)

            if not per_op:
                return {}

            # Weighted baseline (by traffic) — more representative than simple avg
            weighted_sum = sum(v * w for _, v, w in per_op)
            baseline = weighted_sum / total_traffic if total_traffic else 0

            values = [
                {
                    "label": label,
                    "value": value,
                    "traffic_pct": round(
                        (traffic / total_traffic * 100) if total_traffic else 0, 2
                    ),
                }
                for label, value, traffic in per_op
            ]

            return {"baseline": round(baseline, 3), "values": values}
        except Exception:
            logger.debug(
                "get_dimensional_data failed for %s/%s/%s",
                service, metric_name, dimension, exc_info=True,
            )
            return {}

    async def get_inferred_dependencies(self, service_name: str) -> list:
        """Infer service dependencies from trace span data.

        Looks at spans for this service and finds cross-service calls
        (child spans with a different service_name). Returns Dependency-like
        dicts with source, target, and average latency.
        """
        from agenttel_server.models.service import Dependency

        try:
            trace_data = await self.get_trace_data(service_name)
            spans = trace_data.get("spans", [])
            if not spans:
                return []

            # Find services that appear in spans alongside our service
            dep_map: dict[str, list[float]] = {}  # target → [latencies]
            for span in spans:
                svc = span.get("service", "")
                dur = span.get("duration_ms", 0)
                if svc and svc != service_name:
                    dep_map.setdefault(svc, []).append(dur)

            deps = []
            for target, latencies in dep_map.items():
                avg = sum(latencies) / len(latencies) if latencies else 0
                deps.append(Dependency(
                    source=service_name,
                    target=target,
                    avg_latency_ms=round(avg, 1),
                ))
            return deps
        except Exception:
            logger.debug("get_inferred_dependencies failed", exc_info=True)
            return []


# Singleton
query_engine = QueryEngine()
