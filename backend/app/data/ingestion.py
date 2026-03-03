"""OTLP telemetry receiver — ingests AgentTel-enriched traces."""

from __future__ import annotations

import logging
from datetime import datetime

from app.data.discovery import service_discovery
from app.data.storage import storage
from app.models.service import Operation

logger = logging.getLogger(__name__)


class TelemetryIngestion:
    """Receives and processes OTLP telemetry data.

    MVP: HTTP endpoint accepting simplified span JSON.
    Production: Full OTLP gRPC/HTTP protocol.
    """

    async def ingest_spans(self, spans: list[dict[str, object]]) -> int:
        """Process a batch of spans, extract metrics, update storage."""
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

                # Baselines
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

                # Baseline values for anomaly detection
                for key in ["baseline_error_rate", "baseline_latency_p99_ms"]:
                    agenttel_key = f"agenttel.baseline.{key.replace('baseline_', '')}"
                    if agenttel_key in attrs:
                        metrics[key] = float(attrs[agenttel_key])

                if metrics:
                    await storage.record_metrics(service_name, operation_name, metrics)

            processed += 1

        logger.debug("Ingested %d spans", processed)
        return processed


# Singleton
telemetry_ingestion = TelemetryIngestion()
