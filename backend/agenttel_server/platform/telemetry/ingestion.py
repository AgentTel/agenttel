"""OTLP telemetry receiver — ingests AgentTel-enriched traces.

AgentTel spans carry enriched attributes beyond standard OTLP:
  - agenttel.baseline.*          Pre-computed metric baselines
  - agenttel.topology.tier       Service criticality tier
  - agenttel.topology.team       Owning team
  - agenttel.topology.domain     Business domain
  - agenttel.dependency.targets  Downstream dependency list
  - agenttel.dependency.{target}.latency_ms / error_rate
  - agenttel.slo.*               SLO hints (availability target, latency target)
  - agenttel.deploy.*            Deployment context (version, env, region, canary)
  - agenttel.feature.flags       Active feature flags
  - agenttel.user.*              User context (segment, tenant)
  - agenttel.error.*             Error context (category, is_retryable)
  - agenttel.capacity.*          Capacity signals (utilization, queue depth, connections)

Every ingested span produces:
  1. Service + operation auto-discovery (with topology tier)
  2. Dependency auto-discovery (from agenttel.dependency.targets)
  3. Current metric snapshot (metrics table) — baselines + current + capacity
  4. Historical data point (metrics_timeseries table)
  5. Deployment info recorded for deploy correlation
"""

from __future__ import annotations

import json
import logging
import time
from collections import defaultdict
from datetime import datetime, timezone

from ulid import ULID

from agenttel_server.config import settings
from agenttel_server.data.discovery import service_discovery
from agenttel_server.data.storage import storage
from agenttel_server.models.telemetry import AgentTelAttributes
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.telemetry.error_counters import error_counter_store
from agenttel_server.platform.telemetry.errors import span_is_error
from agenttel_server.platform.telemetry.sketches import (
    bucket_for_iso,
    current_minute_bucket,
    is_stale,
    sketch_store,
)

logger = logging.getLogger(__name__)

# Sliding window (seconds) for throughput calculation
_THROUGHPUT_WINDOW = 300  # 5 minutes


def _update_streaming(
    service_name: str,
    operation_name: str,
    duration_ms: float | None,
    is_error: bool,
    recorded_at: str,
) -> None:
    """Feed one span to the streaming p99 sketch and the error counters (issue #58).

    No-op when the timestamp cannot be parsed or is older than
    STALE_SPAN_THRESHOLD_MIN (historical backfill is not allowed to pollute
    live estimates). Each part has its own setting. Tenant comes from the
    ContextVar set by TenantContextMiddleware — same source storage.record_metrics uses.
    """
    bucket = bucket_for_iso(recorded_at)
    if bucket is None:
        return
    if is_stale(bucket, current_minute_bucket()):
        return
    tenant_id = get_tenant_id()
    if duration_ms is not None and settings.slo_streaming_p99_enabled:
        sketch_store.add(tenant_id, service_name, operation_name, bucket, duration_ms)
    if settings.slo_streaming_error_rate_enabled:
        error_counter_store.add(tenant_id, service_name, operation_name, bucket, is_error)


class TelemetryIngestion:
    """Receives and processes OTLP telemetry data.

    MVP: HTTP endpoint accepting simplified span JSON.
    Production: Full OTLP gRPC/HTTP protocol.
    """

    def __init__(self) -> None:
        # Sliding-window span timestamps for throughput_rpm estimation.
        # Key: (service_name, operation_name), Value: list of arrival epochs.
        self._span_timestamps: dict[tuple[str, str], list[float]] = defaultdict(list)

    def _compute_throughput_rpm(self, service_name: str, operation_name: str) -> float:
        """Compute requests-per-minute from recent span arrival timestamps."""
        key = (service_name, operation_name)
        now = time.monotonic()
        cutoff = now - _THROUGHPUT_WINDOW

        # Record current span
        self._span_timestamps[key].append(now)

        # Prune old entries
        timestamps = self._span_timestamps[key]
        self._span_timestamps[key] = [t for t in timestamps if t > cutoff]

        count = len(self._span_timestamps[key])
        if count < 2:
            # With only 1 sample, assume at least 1 rpm if we have a span
            return max(1.0, float(count))

        # Window = time since earliest retained timestamp
        window_seconds = now - self._span_timestamps[key][0]
        window_minutes = window_seconds / 60.0
        return count / max(window_minutes, 1 / 60)  # avoid division by near-zero

    async def ingest_spans(self, spans: list[dict[str, object]]) -> int:
        """Process a batch of spans, extract metrics, update storage.

        Each span may include an optional ``recorded_at`` ISO timestamp for
        historical backfill.  If absent, the current UTC time is used.

        Uses ``AgentTelAttributes.from_span_attributes()`` to extract all
        30+ agenttel.* attributes from span data.
        """
        processed = 0

        for span in spans:
            service_name = str(span.get("service_name", ""))
            operation_name = str(span.get("operation_name", ""))
            if not service_name or not operation_name:
                continue

            # Extract all AgentTel enriched attributes
            raw_attrs = span.get("attributes", {})
            tel = AgentTelAttributes.from_span_attributes(raw_attrs)

            # Auto-discover service (pass topology tier from enriched attrs)
            if tel.topology_tier and isinstance(raw_attrs, dict):
                raw_attrs["agenttel.topology.tier"] = tel.topology_tier
            await service_discovery.discover_service(service_name, span)
            await service_discovery.discover_operation(service_name, operation_name, span)

            # Build metrics dict from enriched attributes
            metrics: dict[str, float] = {}

            # Baselines from AgentTel SDK
            if tel.baseline_latency_p50_ms is not None:
                metrics["latency_p50_ms"] = tel.baseline_latency_p50_ms
            if tel.baseline_latency_p99_ms is not None:
                metrics["latency_p99_ms"] = tel.baseline_latency_p99_ms
                metrics["baseline_latency_p99_ms"] = tel.baseline_latency_p99_ms
            if tel.baseline_error_rate is not None:
                metrics["error_rate"] = tel.baseline_error_rate
                metrics["baseline_error_rate"] = tel.baseline_error_rate
            if tel.baseline_throughput_rpm is not None:
                metrics["throughput_rpm"] = tel.baseline_throughput_rpm
                metrics["baseline_throughput_rpm"] = tel.baseline_throughput_rpm
            else:
                # No SDK baseline — compute from span arrival rate
                metrics["throughput_rpm"] = self._compute_throughput_rpm(
                    service_name, operation_name,
                )

            # Current values from span
            duration_ms: float | None = None
            if "duration_ms" in span:
                duration_ms = float(span["duration_ms"])
                metrics["current_latency_ms"] = duration_ms
            if "status_code" in span:
                metrics["is_error"] = 1.0 if span_is_error(span) else 0.0

            # Capacity signals
            if tel.capacity_utilization is not None:
                metrics["capacity_utilization"] = tel.capacity_utilization
            if tel.capacity_queue_depth is not None:
                metrics["capacity_queue_depth"] = float(tel.capacity_queue_depth)
            if tel.capacity_connections_active is not None:
                metrics["capacity_connections_active"] = float(tel.capacity_connections_active)

            # SLO hints (store as metrics for agent consumption)
            if tel.slo_availability_target is not None:
                metrics["slo_availability_target"] = tel.slo_availability_target
            if tel.slo_latency_target_ms is not None:
                metrics["slo_latency_target_ms"] = tel.slo_latency_target_ms

            # Deployment info (store version as metric for deploy correlation)
            if tel.deploy_version is not None:
                metrics["deploy_version_hash"] = float(hash(tel.deploy_version) % 2**31)

            recorded_at = str(
                span.get("recorded_at", datetime.now(timezone.utc).isoformat())
            )

            # Feed the streaming p99 sketch and error counters (issue #58).
            # Skipped for stale spans and historical backfill so we don't
            # pollute live estimates; the existing metric writes are still made.
            _update_streaming(service_name, operation_name, duration_ms, span_is_error(span), recorded_at)

            if metrics:
                await storage.record_metrics(service_name, operation_name, metrics)

                # Record to timeseries for historical trend analysis
                for metric_name, value in metrics.items():
                    await storage.record_timeseries(
                        service_name, operation_name, metric_name, value, recorded_at,
                    )

            # Persist span record for trace storage
            try:
                span_id = str(span.get("span_id", str(ULID())))
                trace_id = str(span.get("trace_id", span_id))
                await storage.save_span({
                    "id": span_id,
                    "trace_id": trace_id,
                    "parent_span_id": span.get("parent_span_id"),
                    "service_name": service_name,
                    "operation_name": operation_name,
                    "span_kind": str(span.get("span_kind", "INTERNAL")),
                    "status_code": str(span.get("status_code", "OK")),
                    "start_time": str(span.get("start_time", recorded_at)),
                    "end_time": str(span.get("end_time", recorded_at)),
                    "duration_ms": float(span.get("duration_ms", 0)),
                    "attributes": json.dumps(raw_attrs if isinstance(raw_attrs, dict) else {}),
                    "events": json.dumps(span.get("events", [])),
                    "recorded_at": recorded_at,
                })
            except Exception:
                logger.debug("Failed to persist span for %s/%s", service_name, operation_name, exc_info=True)

            # Publish anomaly events if detected
            if tel.anomaly_detected:
                try:
                    from agenttel_server.agents.coordinator import coordinator
                    await coordinator.publish_event("anomaly_detected", {
                        "service": service_name,
                        "operation": operation_name,
                        "pattern": tel.anomaly_pattern,
                        "score": tel.anomaly_score,
                    })
                except Exception:
                    pass

            # Auto-discover dependencies from AgentTel enrichment
            for target in tel.dependency_targets:
                await service_discovery.discover_dependency(
                    service_name, target, span,
                )
                # Record dependency metrics if present
                dep_m = tel.dependency_metrics.get(target, {})
                dep_lat = dep_m.get("latency_ms")
                dep_err = dep_m.get("error_rate")
                if dep_lat is not None or dep_err is not None:
                    await self._update_dependency_metrics(
                        service_name, target, dep_lat, dep_err,
                    )

            processed += 1

        logger.debug("Ingested %d spans", processed)
        return processed

    async def ingest_spans_batch(self, spans: list[dict[str, object]]) -> int:
        """Process spans in batch mode with bulk DB writes for performance.

        Used for historical backfill (e.g. demo seed with 24h of data).
        Discovery is done per-span, but metric writes are batched.
        """
        if not spans:
            return 0

        metric_rows: list[tuple[str, str, str, float, str]] = []
        ts_rows: list[tuple[str, str, str, float, str]] = []
        span_records: list[dict] = []
        processed = 0

        for span in spans:
            service_name = str(span.get("service_name", ""))
            operation_name = str(span.get("operation_name", ""))
            if not service_name or not operation_name:
                continue

            # Auto-discover service and operation
            await service_discovery.discover_service(service_name, span)
            await service_discovery.discover_operation(service_name, operation_name, span)

            # Extract all AgentTel enriched attributes
            raw_attrs = span.get("attributes", {})
            tel = AgentTelAttributes.from_span_attributes(raw_attrs)

            # Build metrics dict from enriched attributes
            metrics: dict[str, float] = {}

            if tel.baseline_latency_p50_ms is not None:
                metrics["latency_p50_ms"] = tel.baseline_latency_p50_ms
            if tel.baseline_latency_p99_ms is not None:
                metrics["latency_p99_ms"] = tel.baseline_latency_p99_ms
                metrics["baseline_latency_p99_ms"] = tel.baseline_latency_p99_ms
            if tel.baseline_error_rate is not None:
                metrics["error_rate"] = tel.baseline_error_rate
                metrics["baseline_error_rate"] = tel.baseline_error_rate
            if tel.baseline_throughput_rpm is not None:
                metrics["throughput_rpm"] = tel.baseline_throughput_rpm
                metrics["baseline_throughput_rpm"] = tel.baseline_throughput_rpm

            batch_duration_ms: float | None = None
            if "duration_ms" in span:
                batch_duration_ms = float(span["duration_ms"])
                metrics["current_latency_ms"] = batch_duration_ms
            if "status_code" in span:
                metrics["is_error"] = 1.0 if span_is_error(span) else 0.0

            # Capacity signals
            if tel.capacity_utilization is not None:
                metrics["capacity_utilization"] = tel.capacity_utilization
            if tel.capacity_queue_depth is not None:
                metrics["capacity_queue_depth"] = float(tel.capacity_queue_depth)
            if tel.capacity_connections_active is not None:
                metrics["capacity_connections_active"] = float(tel.capacity_connections_active)

            # SLO hints
            if tel.slo_availability_target is not None:
                metrics["slo_availability_target"] = tel.slo_availability_target
            if tel.slo_latency_target_ms is not None:
                metrics["slo_latency_target_ms"] = tel.slo_latency_target_ms

            # Deployment info
            if tel.deploy_version is not None:
                metrics["deploy_version_hash"] = float(hash(tel.deploy_version) % 2**31)

            recorded_at = str(
                span.get("recorded_at", datetime.now(timezone.utc).isoformat())
            )

            # Feed the streaming p99 sketch and error counters (issue #58). Same
            # gating as ingest_spans: stale buckets and historical backfill skip them.
            _update_streaming(
                service_name, operation_name, batch_duration_ms, span_is_error(span), recorded_at,
            )

            for metric_name, value in metrics.items():
                row = (service_name, operation_name, metric_name, value, recorded_at)
                metric_rows.append(row)
                ts_rows.append(row)

            # Collect span record for batch persistence
            span_id = str(span.get("span_id", str(ULID())))
            trace_id = str(span.get("trace_id", span_id))
            span_records.append({
                "id": span_id,
                "trace_id": trace_id,
                "parent_span_id": span.get("parent_span_id"),
                "service_name": service_name,
                "operation_name": operation_name,
                "span_kind": str(span.get("span_kind", "INTERNAL")),
                "status_code": str(span.get("status_code", "OK")),
                "start_time": str(span.get("start_time", recorded_at)),
                "end_time": str(span.get("end_time", recorded_at)),
                "duration_ms": float(span.get("duration_ms", 0)),
                "attributes": json.dumps(raw_attrs if isinstance(raw_attrs, dict) else {}),
                "events": json.dumps(span.get("events", [])),
                "recorded_at": recorded_at,
            })

            # Dependency discovery (still per-span for correctness)
            for target in tel.dependency_targets:
                await service_discovery.discover_dependency(
                    service_name, target, span,
                )
                dep_m = tel.dependency_metrics.get(target, {})
                dep_lat = dep_m.get("latency_ms")
                dep_err = dep_m.get("error_rate")
                if dep_lat is not None or dep_err is not None:
                    await self._update_dependency_metrics(
                        service_name, target, dep_lat, dep_err,
                    )

            processed += 1

        # Bulk write metrics and timeseries
        if metric_rows:
            await storage.record_metrics_batch(metric_rows)
        if ts_rows:
            await storage.record_timeseries_batch(ts_rows)

        # Bulk write span records
        if span_records:
            try:
                await storage.save_spans_batch(span_records)
            except Exception:
                logger.debug("Failed to batch-persist %d spans", len(span_records), exc_info=True)

        logger.debug("Batch-ingested %d spans (%d metric rows)", processed, len(ts_rows))
        return processed

    @staticmethod
    async def _update_dependency_metrics(
        source: str,
        target: str,
        latency_ms: float | None,
        error_rate: float | None,
    ) -> None:
        """Update dependency latency/error_rate in the dependencies table."""
        updates: list[str] = []
        params: list[object] = []
        if latency_ms is not None:
            updates.append("avg_latency_ms = ?")
            params.append(latency_ms)
        if error_rate is not None:
            updates.append("error_rate = ?")
            params.append(error_rate)
        if not updates:
            return
        params.extend([source, target])
        await storage.db.execute(
            f"UPDATE dependencies SET {', '.join(updates)} WHERE source = ? AND target = ?",
            params,
        )
        await storage.db.commit()


# Singleton
telemetry_ingestion = TelemetryIngestion()
