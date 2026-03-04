"""OTLP telemetry receiver — ingests AgentTel-enriched traces.

AgentTel spans carry enriched attributes beyond standard OTLP:
  - agenttel.baseline.*          Pre-computed metric baselines
  - agenttel.topology.tier       Service criticality tier
  - agenttel.dependency.targets  Downstream dependency list
  - agenttel.dependency.{target}.latency_ms / error_rate

Every ingested span produces:
  1. Service + operation auto-discovery
  2. Dependency auto-discovery (from agenttel.dependency.targets)
  3. Current metric snapshot (metrics table)
  4. Historical data point (metrics_timeseries table)
"""

from __future__ import annotations

import logging
from datetime import datetime

from app.data.discovery import service_discovery
from app.data.storage import storage

logger = logging.getLogger(__name__)


class TelemetryIngestion:
    """Receives and processes OTLP telemetry data.

    MVP: HTTP endpoint accepting simplified span JSON.
    Production: Full OTLP gRPC/HTTP protocol.
    """

    async def ingest_spans(self, spans: list[dict[str, object]]) -> int:
        """Process a batch of spans, extract metrics, update storage.

        Each span may include an optional ``recorded_at`` ISO timestamp for
        historical backfill.  If absent, the current UTC time is used.
        """
        processed = 0

        for span in spans:
            service_name = str(span.get("service_name", ""))
            operation_name = str(span.get("operation_name", ""))
            if not service_name or not operation_name:
                continue

            # Auto-discover service and operation
            await service_discovery.discover_service(service_name, span)
            await service_discovery.discover_operation(service_name, operation_name, span)

            # Extract AgentTel attributes and update metrics
            attrs = span.get("attributes", {})
            if isinstance(attrs, dict):
                metrics: dict[str, float] = {}

                # Baselines from AgentTel SDK
                for key in [
                    "latency_p50_ms", "latency_p99_ms", "error_rate",
                    "throughput_rpm",
                ]:
                    agenttel_key = f"agenttel.baseline.{key}"
                    if agenttel_key in attrs:
                        metrics[key] = float(attrs[agenttel_key])

                # Current values from span
                if "duration_ms" in span:
                    metrics["current_latency_ms"] = float(span["duration_ms"])
                if "status_code" in span:
                    metrics["is_error"] = 1.0 if int(span["status_code"]) >= 400 else 0.0

                # Baseline values for agent anomaly detection
                for key in ["baseline_error_rate", "baseline_latency_p99_ms"]:
                    agenttel_key = f"agenttel.baseline.{key.replace('baseline_', '')}"
                    if agenttel_key in attrs:
                        metrics[key] = float(attrs[agenttel_key])

                if metrics:
                    await storage.record_metrics(service_name, operation_name, metrics)

                    # Record to timeseries for historical trend analysis
                    recorded_at = str(
                        span.get("recorded_at", datetime.utcnow().isoformat())
                    )
                    for metric_name, value in metrics.items():
                        await storage.record_timeseries(
                            service_name, operation_name, metric_name, value, recorded_at,
                        )

                # Auto-discover dependencies from AgentTel enrichment
                dep_targets = attrs.get("agenttel.dependency.targets")
                if isinstance(dep_targets, list):
                    for target in dep_targets:
                        target = str(target)
                        await service_discovery.discover_dependency(
                            service_name, target, span,
                        )
                        # Record dependency metrics if present
                        dep_lat_key = f"agenttel.dependency.{target}.latency_ms"
                        dep_err_key = f"agenttel.dependency.{target}.error_rate"
                        dep_lat = attrs.get(dep_lat_key)
                        dep_err = attrs.get(dep_err_key)
                        if dep_lat is not None or dep_err is not None:
                            await self._update_dependency_metrics(
                                service_name,
                                target,
                                float(dep_lat) if dep_lat is not None else None,
                                float(dep_err) if dep_err is not None else None,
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
        processed = 0

        for span in spans:
            service_name = str(span.get("service_name", ""))
            operation_name = str(span.get("operation_name", ""))
            if not service_name or not operation_name:
                continue

            # Auto-discover service and operation
            await service_discovery.discover_service(service_name, span)
            await service_discovery.discover_operation(service_name, operation_name, span)

            attrs = span.get("attributes", {})
            if isinstance(attrs, dict):
                metrics: dict[str, float] = {}

                for key in [
                    "latency_p50_ms", "latency_p99_ms", "error_rate",
                    "throughput_rpm",
                ]:
                    agenttel_key = f"agenttel.baseline.{key}"
                    if agenttel_key in attrs:
                        metrics[key] = float(attrs[agenttel_key])

                if "duration_ms" in span:
                    metrics["current_latency_ms"] = float(span["duration_ms"])
                if "status_code" in span:
                    metrics["is_error"] = 1.0 if int(span["status_code"]) >= 400 else 0.0

                for key in ["baseline_error_rate", "baseline_latency_p99_ms"]:
                    agenttel_key = f"agenttel.baseline.{key.replace('baseline_', '')}"
                    if agenttel_key in attrs:
                        metrics[key] = float(attrs[agenttel_key])

                recorded_at = str(
                    span.get("recorded_at", datetime.utcnow().isoformat())
                )

                for metric_name, value in metrics.items():
                    row = (service_name, operation_name, metric_name, value, recorded_at)
                    metric_rows.append(row)
                    ts_rows.append(row)

                # Dependency discovery (still per-span for correctness)
                dep_targets = attrs.get("agenttel.dependency.targets")
                if isinstance(dep_targets, list):
                    for target in dep_targets:
                        target = str(target)
                        await service_discovery.discover_dependency(
                            service_name, target, span,
                        )
                        dep_lat_key = f"agenttel.dependency.{target}.latency_ms"
                        dep_err_key = f"agenttel.dependency.{target}.error_rate"
                        dep_lat = attrs.get(dep_lat_key)
                        dep_err = attrs.get(dep_err_key)
                        if dep_lat is not None or dep_err is not None:
                            await self._update_dependency_metrics(
                                service_name,
                                target,
                                float(dep_lat) if dep_lat is not None else None,
                                float(dep_err) if dep_err is not None else None,
                            )

            processed += 1

        # Bulk write metrics and timeseries
        if metric_rows:
            await storage.record_metrics_batch(metric_rows)
        if ts_rows:
            await storage.record_timeseries_batch(ts_rows)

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
