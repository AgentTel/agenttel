"""Span ingestion: OTLP spans in, telemetry store out (spec §6.3).

    flat spans (from /v1/traces, /api/ingest/spans, the demo seed)
      │ span_records.build_span_records(): time, clamps, error, weight, names, typed attributes
      │ apply_operation_cap(): at most MAX_OPERATIONS_PER_SERVICE names per service
      ▼
    telemetry_store.write_spans(tenant, records, dedup_token)   ← fails → TelemetryStoreUnavailableError (503)
      │ only after the write succeeds:
      ├─ sketches + error counters (live p99 and error rate, via Redis)
      ├─ first sight of a service / operation / dependency → Postgres (cached; best effort)
      ├─ anomaly events from the AgentTel SDK (at most one per operation a minute) → ingest_events
      └─ a service.version the service hadn't run before → a deploy (platform/deployments.py)

Ingest no longer writes the ``metrics`` snapshot, per-span ``metrics_timeseries``
rows or dependency metrics: the worker's derive pass builds those from the
store (platform/telemetry/derive.py), so Postgres writes don't grow with
traffic or ingest replicas.
"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone

from agenttel_server.config import settings
from agenttel_server.data.discovery import service_discovery
from agenttel_server.data.storage import storage
from agenttel_server.models.deployment import DeploymentSource
from agenttel_server.models.events import AgentEvent, EventType
from agenttel_server.models.telemetry import AgentTelAttributes
from agenttel_server.models.telemetry_store import SpanRecord
from agenttel_server.platform import prometheus
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.deployments import deploy_tracker, environment_of
from agenttel_server.platform.telemetry.error_counters import error_counter_store
from agenttel_server.platform.telemetry.ingest_events import ingest_events
from agenttel_server.platform.telemetry.sketches import (
    current_minute_bucket,
    is_stale,
    sketch_store,
)
from agenttel_server.platform.telemetry.span_records import (
    apply_operation_cap,
    build_span_records,
    dedup_token,
)
from agenttel_server.platform.telemetry_store import telemetry_store

logger = logging.getLogger(__name__)

# First-sight caches hold at most this many keys of each kind per process.
FIRST_SIGHT_CACHE_SIZE = 200_000
# The SDK flags every span while an anomaly lasts; agents need one event, not thousands.
ANOMALY_EVENT_INTERVAL_SEC = 60.0
# Services whose known operation names this process keeps for the cap (each up to the cap).
KNOWN_OPERATIONS_SERVICES = 20_000


@dataclass
class IngestOutcome:
    """What one request's spans became."""

    accepted: int = 0
    rejected: int = 0  # older than the raw retention (OTLP partial success)
    truncated: int = 0  # attributes or events cut or dropped
    renamed: int = 0  # operations over the per-service cap, stored as __other__


def _update_streaming(record: SpanRecord, tenant_id: str) -> None:
    """Feed one span to the live p99 sketch and error counters, by the span's own time.

    Spans older than STALE_SPAN_THRESHOLD_MIN (late or backfilled) don't
    touch the live estimates; they're still in the store.
    """
    bucket = int(record.end_time.timestamp() // 60)
    if is_stale(bucket, current_minute_bucket()):
        return
    if settings.slo_streaming_p99_enabled:
        sketch_store.add(tenant_id, record.service_name, record.operation_name, bucket, record.duration_ms)
    if settings.slo_streaming_error_rate_enabled:
        error_counter_store.add(
            tenant_id, record.service_name, record.operation_name, bucket, record.is_error, record.sample_weight,
        )


class _LruSet:
    """A bounded set: the oldest keys are forgotten first (and rediscovered, idempotently)."""

    def __init__(self, size: int) -> None:
        self._keys: OrderedDict[tuple, None] = OrderedDict()
        self._size = size

    def __contains__(self, key: tuple) -> bool:
        if key in self._keys:
            self._keys.move_to_end(key)
            return True
        return False

    def add(self, key: tuple) -> None:
        self._keys[key] = None
        self._keys.move_to_end(key)
        while len(self._keys) > self._size:
            self._keys.popitem(last=False)

    def clear(self) -> None:
        self._keys.clear()


class TelemetryIngestion:
    """Receives spans and stores them through the telemetry store."""

    def __init__(self) -> None:
        self._services = _LruSet(FIRST_SIGHT_CACHE_SIZE)
        self._operations = _LruSet(FIRST_SIGHT_CACHE_SIZE)
        self._dependencies = _LruSet(FIRST_SIGHT_CACHE_SIZE)
        # Known operation names per (tenant, service), for the cardinality cap (LRU-bounded).
        self._operation_names: OrderedDict[tuple[str, str], set[str]] = OrderedDict()
        # When each (tenant, service, operation) last raised an anomaly event.
        self._anomaly_sent: OrderedDict[tuple[str, str, str], float] = OrderedDict()

    async def ingest(self, spans: Iterable[Mapping[str, object]]) -> IngestOutcome:
        """Store one request's spans for the caller's tenant. Raises when the store can't take them."""
        tenant_id = get_tenant_id()
        built = build_span_records(
            spans, now=datetime.now(timezone.utc), raw_retention_days=settings.retention_raw_days,
        )
        outcome = IngestOutcome(rejected=built.rejected, truncated=built.truncated)
        prometheus.INGEST_SPANS.labels("rejected").inc(built.rejected)
        prometheus.INGEST_SPANS.labels("truncated").inc(built.truncated)
        if built.invalid_weights:
            logger.debug("%d spans had unusable sampling data; counted with weight 1", built.invalid_weights)
        if not built.records:
            return outcome
        known, unreadable = await self._known_operations(tenant_id, {r.service_name for r in built.records})
        outcome.renamed = apply_operation_cap(built.records, known, settings.max_operations_per_service)
        prometheus.INGEST_SPANS.labels("renamed").inc(outcome.renamed)
        for (service_name, names) in known.items():
            if service_name in unreadable:
                continue  # Postgres didn't answer: read the real names on the next request
            cache_key = (tenant_id, service_name)
            self._operation_names[cache_key] = names
            self._operation_names.move_to_end(cache_key)
        while len(self._operation_names) > KNOWN_OPERATIONS_SERVICES:
            self._operation_names.popitem(last=False)
        if outcome.renamed:
            logger.warning(
                "%d spans over the per-service operation cap (%d) stored as __other__ (tenant %s)",
                outcome.renamed, settings.max_operations_per_service, tenant_id,
            )

        await telemetry_store.write_spans(
            tenant_id, built.records, dedup_token=dedup_token(tenant_id, built.records),
        )
        outcome.accepted = len(built.records)
        prometheus.INGEST_SPANS.labels("accepted").inc(outcome.accepted)

        for record in built.records:
            _update_streaming(record, tenant_id)
        tels = [AgentTelAttributes.from_span_attributes(r.attributes) for r in built.records]
        await self._discover(tenant_id, built.records, tels)
        await self._publish_anomalies(tenant_id, built.records, tels)
        await self._notice_deploys(built.records)
        return outcome

    async def ingest_spans(self, spans: Iterable[Mapping[str, object]]) -> int:
        """``ingest`` returning just the number of spans stored."""
        return (await self.ingest(spans)).accepted

    async def ingest_spans_batch(self, spans: Iterable[Mapping[str, object]]) -> int:
        """Same as ``ingest_spans`` (historical backfill used a separate path before)."""
        return await self.ingest_spans(spans)

    async def _known_operations(
        self, tenant_id: str, services: set[str],
    ) -> tuple[dict[str, set[str]], set[str]]:
        """Known operation names per service, and the services whose names couldn't be read."""
        known: dict[str, set[str]] = {}
        unreadable: set[str] = set()
        for service_name in services:
            names = self._operation_names.get((tenant_id, service_name))
            if names is None:
                try:
                    names = {op.name for op in await storage.get_operations(service_name)}
                except Exception:
                    logger.debug("operations of %s unavailable; cap counts from now", service_name, exc_info=True)
                    names = set()
                    unreadable.add(service_name)
            known[service_name] = names
        return known, unreadable

    async def _discover(
        self, tenant_id: str, records: list[SpanRecord], tels: list[AgentTelAttributes],
    ) -> None:
        """Insert services, operations and dependencies the first time this process sees them.

        A key is marked only after its write succeeds, so a Postgres blip
        never hides a new service: the next span tries again.
        """
        failures = 0
        for record, tel in zip(records, tels):
            span = {
                "attributes": record.attributes,
                "resource_attributes": record.resource_attributes,
                "span_kind": record.span_kind,
            }
            service_key = (tenant_id, record.service_name)
            operation_key = (tenant_id, record.service_name, record.operation_name)
            try:
                if service_key not in self._services:
                    await service_discovery.discover_service(record.service_name, span)
                    self._services.add(service_key)
                if operation_key not in self._operations:
                    await service_discovery.discover_operation(record.service_name, record.operation_name, span)
                    self._operations.add(operation_key)
                for target in tel.dependency_targets:
                    dependency_key = (tenant_id, record.service_name, target)
                    if dependency_key not in self._dependencies:
                        await service_discovery.discover_dependency(record.service_name, target, span)
                        self._dependencies.add(dependency_key)
            except Exception:
                failures += 1
                if failures == 1:
                    logger.warning(
                        "discovery of %s/%s failed; retried on its next span",
                        record.service_name, record.operation_name, exc_info=True,
                    )
        if failures > 1:
            # One warning per request, not one per span, while Postgres is down.
            logger.warning("discovery failed for %d more spans in this request", failures - 1)

    async def _publish_anomalies(
        self, tenant_id: str, records: list[SpanRecord], tels: list[AgentTelAttributes],
    ) -> None:
        now = time.monotonic()
        for record, tel in zip(records, tels):
            if not tel.anomaly_detected:
                continue
            key = (tenant_id, record.service_name, record.operation_name)
            sent = self._anomaly_sent.get(key)
            if sent is not None and now - sent < ANOMALY_EVENT_INTERVAL_SEC:
                continue
            self._anomaly_sent[key] = now
            self._anomaly_sent.move_to_end(key)
            while len(self._anomaly_sent) > FIRST_SIGHT_CACHE_SIZE:
                self._anomaly_sent.popitem(last=False)
            await ingest_events.publish(AgentEvent(
                event_type=EventType.ANOMALY_DETECTED,
                source_agent="ingestion-pipeline",
                data={
                    "service": record.service_name,
                    "operation": record.operation_name,
                    "pattern": tel.anomaly_pattern,
                    "score": tel.anomaly_score,
                },
                tenant_id=tenant_id,
            ))

    async def _notice_deploys(self, records: list[SpanRecord]) -> None:
        """Each service's versions in this request, earliest first, to the deploy tracker.

        A version the service hadn't run before is a deploy, timed by its first span
        here. Best effort: the spans are stored; a version that couldn't be checked
        is checked again on its next span.
        """
        first: dict[tuple[str, str], SpanRecord] = {}
        for record in records:
            version = record.resource_attributes.get("service.version")
            if not version:
                continue
            key = (record.service_name, version)
            seen = first.get(key)
            if seen is None or record.start_time < seen.start_time:
                first[key] = record
        failures = 0
        for (service, version), record in sorted(first.items(), key=lambda item: item[1].start_time):
            try:
                await deploy_tracker.observe(
                    service, version, at=record.start_time,
                    environment=environment_of(record.resource_attributes),
                    source=DeploymentSource.DETECTED,
                )
            except Exception:
                failures += 1
                if failures == 1:
                    logger.warning("checking %s %s for a deploy failed; checked on its next span",
                                   service, version, exc_info=True)

    def forget(self) -> None:
        """Drop the first-sight caches (tests, and after a tenant is deleted)."""
        self._services.clear()
        self._operations.clear()
        self._dependencies.clear()
        self._operation_names.clear()
        self._anomaly_sent.clear()


# Singleton
telemetry_ingestion = TelemetryIngestion()
