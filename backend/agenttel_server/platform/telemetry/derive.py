"""The derive pass: Postgres state built from telemetry, in the worker.

Ingest writes telemetry only; this pass keeps the control plane's view of it
current, every DERIVE_INTERVAL_SEC, one tenant at a time:

    telemetry_store.operation_activity(tenant, since = now - DERIVE_LOOKBACK)
        │ per operation: last seen, weighted span count, the latest
        │ agenttel.* attributes and service.version / deployment.environment
    telemetry_store.latest_metric_values(tenant, since)
        │ per operation: each OTLP metric's newest value
        ▼
    metrics snapshot ...... SDK baselines, SLO hints, deploy version hash,
                            OTLP metrics (a measured value beats a declared baseline)
    operations ............ created if ingest's first sight missed them; last_seen
                            (at most once a minute) and the chart columns
    services .............. tier, team, domain, last_seen, dependencies and their metrics
    telemetry_store.service_edges(tenant, the EDGE_WINDOW that ended EDGE_LAG ago)
        │ every EDGE_INTERVAL_SEC: calls between services and to leaves, from traces (#188)
        ▼
    dependencies .......... measured calls, errors and latency per edge (the SDK's
                            declared values stay in their own columns)

Writes only what changed since the last pass (a full rewrite every
FULL_REWRITE_SEC heals any drift), so Postgres writes follow how often
values change, not how many operations there are. Each tenant is in its own
try: one tenant's failure, or the store or Postgres being down, skips that
tenant until the next pass.
"""

from __future__ import annotations

import asyncio
import logging
import time
import zlib
from collections.abc import Mapping
from datetime import datetime, timedelta, timezone

from agenttel_server.data.storage import storage
from agenttel_server.models.service import Dependency, Operation, Service
from agenttel_server.models.telemetry import AgentTelAttributes
from agenttel_server.models.telemetry_store import AttributeValue, OperationActivity, OperationKey
from agenttel_server.platform import prometheus
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.telemetry.server_values import with_server_values
from agenttel_server.platform.telemetry_store import telemetry_store

logger = logging.getLogger(__name__)

DERIVE_INTERVAL_SEC = 15
DERIVE_LOOKBACK = timedelta(minutes=5)
# Service edges from traces (#188): a 5-minute window, measured once a minute, ending 30 s
# ago so a child span exported a little after its parent is still matched.
EDGE_INTERVAL_SEC = 60
EDGE_WINDOW = timedelta(minutes=5)
EDGE_LAG = timedelta(seconds=30)
FULL_REWRITE_SEC = 3600
# The sketch aggregator writes these to the snapshot itself, fresher than its points.
SERVER_COMPUTED_PREFIX = "computed_"


def deploy_version_hash(version: str) -> float:
    """A stable number for a deploy version (``hash()`` changed with every process restart)."""
    return float(zlib.crc32(version.encode()) % 2**31)


def snapshot_values(latest: Mapping[str, AttributeValue]) -> dict[str, float]:
    """The ``metrics`` snapshot values one operation's latest attributes give."""
    tel = AgentTelAttributes.from_span_attributes(dict(latest))
    values: dict[str, float] = {}
    if tel.baseline_latency_p50_ms is not None:
        values["latency_p50_ms"] = tel.baseline_latency_p50_ms
    if tel.baseline_latency_p99_ms is not None:
        values["latency_p99_ms"] = values["baseline_latency_p99_ms"] = tel.baseline_latency_p99_ms
    if tel.baseline_error_rate is not None:
        values["error_rate"] = values["baseline_error_rate"] = tel.baseline_error_rate
    if tel.baseline_throughput_rpm is not None:
        values["throughput_rpm"] = values["baseline_throughput_rpm"] = tel.baseline_throughput_rpm
    if tel.slo_availability_target is not None:
        values["slo_availability_target"] = tel.slo_availability_target
    if tel.slo_latency_target_ms is not None:
        values["slo_latency_target_ms"] = tel.slo_latency_target_ms
    version = tel.deploy_version or latest.get("service.version")
    if version:
        values["deploy_version_hash"] = deploy_version_hash(str(version))
    return values


def _minute(when: datetime) -> str:
    return when.astimezone(timezone.utc).replace(second=0, microsecond=0).isoformat()


class DerivePass:
    """Remembers what it wrote per tenant, so each pass writes only changes."""

    def __init__(self) -> None:
        self._snapshot: dict[str, dict[tuple[str, str, str], float]] = {}
        self._operations: dict[str, dict[tuple[str, str], tuple]] = {}
        self._services: dict[str, dict[str, tuple]] = {}
        self._edges_at: dict[str, float] = {}  # monotonic, per tenant
        self._full_at: float | None = None

    async def run_loop(self) -> None:
        logger.info("Derive pass started (every %ds)", DERIVE_INTERVAL_SEC)
        try:
            while True:
                await self.run_once()
                await asyncio.sleep(DERIVE_INTERVAL_SEC)
        except asyncio.CancelledError:
            logger.info("Derive pass stopped")
            raise

    async def run_once(self) -> None:
        started = time.monotonic()
        if self._full_at is None or started - self._full_at >= FULL_REWRITE_SEC:
            self._snapshot.clear()
            self._operations.clear()
            self._services.clear()
            self._full_at = started
        caller = get_tenant_id()
        try:
            with prometheus.background_pass("derive"):
                for tenant_id in await storage.list_active_tenant_ids():
                    try:
                        await self.derive_tenant(tenant_id)
                        if started - self._edges_at.get(tenant_id, -EDGE_INTERVAL_SEC) >= EDGE_INTERVAL_SEC:
                            await self.derive_edges(tenant_id)
                            self._edges_at[tenant_id] = started
                    except Exception:
                        logger.warning("derive pass skipped tenant %s", tenant_id, exc_info=True)
        except Exception:
            logger.warning("derive pass could not list tenants", exc_info=True)
        finally:
            set_tenant_id(caller)

    async def derive_edges(self, tenant_id: str) -> None:
        """The tenant's calls between services, measured from its traces, into ``dependencies``."""
        now = datetime.now(timezone.utc)
        end = now - EDGE_LAG
        edges = await telemetry_store.service_edges(tenant_id, end - EDGE_WINDOW, end)
        if not edges:
            return
        set_tenant_id(tenant_id)
        await storage.save_measured_dependencies(
            edges, measured_at=now, window_seconds=EDGE_WINDOW.total_seconds(),
        )

    async def derive_tenant(self, tenant_id: str) -> None:
        now = datetime.now(timezone.utc)
        activity = await telemetry_store.operation_activity(tenant_id, now - DERIVE_LOOKBACK)
        metric_values = await telemetry_store.latest_metric_values(tenant_id, now - DERIVE_LOOKBACK)
        if not activity and not metric_values:
            return
        set_tenant_id(tenant_id)
        await self._write_snapshot(tenant_id, activity, metric_values, now)
        if not activity:
            return
        by_service: dict[str, dict[OperationKey, OperationActivity]] = {}
        for key, entry in activity.items():
            by_service.setdefault(key.service_name, {})[key] = entry
        snapshot = await storage.get_metrics_batch(
            [(k.service_name, k.operation_name) for k in activity],
        )
        for service_name, operations in by_service.items():
            await self._write_service(tenant_id, service_name, operations, now)
            await self._write_operations(tenant_id, service_name, operations, snapshot)

    async def _write_snapshot(
        self,
        tenant_id: str,
        activity: Mapping[OperationKey, OperationActivity],
        metric_values: Mapping[OperationKey, Mapping[str, float]],
        now: datetime,
    ) -> None:
        cells: dict[tuple[str, str, str], float] = {}
        for key, entry in activity.items():
            for metric, value in snapshot_values(entry.latest).items():
                cells[(key.service_name, key.operation_name or "", metric)] = value
        for key, values in metric_values.items():
            for metric, value in values.items():
                if not metric.startswith(SERVER_COMPUTED_PREFIX):
                    cells[(key.service_name, key.operation_name or "", metric)] = value
        written = self._snapshot.setdefault(tenant_id, {})
        changed = {cell: value for cell, value in cells.items() if written.get(cell) != value}
        if not changed:
            return
        stamp = now.isoformat()
        await storage.record_metrics_batch([(s, o, m, v, stamp) for (s, o, m), v in changed.items()])
        written.update(changed)

    async def _write_service(
        self,
        tenant_id: str,
        service_name: str,
        operations: Mapping[OperationKey, OperationActivity],
        now: datetime,
    ) -> None:
        newest = max(operations.values(), key=lambda e: e.last_seen)
        tel = AgentTelAttributes.from_span_attributes(dict(newest.latest))
        targets: dict[str, dict[str, float]] = {}
        for entry in operations.values():
            parsed = AgentTelAttributes.from_span_attributes(dict(entry.latest))
            for target in parsed.dependency_targets:
                targets.setdefault(target, {}).update(parsed.dependency_metrics.get(target, {}))
        state = (
            tel.topology_tier, tel.topology_team, tel.topology_domain, _minute(newest.last_seen),
            tuple(sorted((t, tuple(sorted(m.items()))) for t, m in targets.items())),
        )
        known = self._services.setdefault(tenant_id, {})
        if known.get(service_name) == state:
            return
        service = await storage.get_service(service_name) or Service(
            name=service_name, first_seen=newest.last_seen,
        )
        if tel.topology_tier:
            service.tier = tel.topology_tier
        service.team = tel.topology_team or service.team
        service.domain = tel.topology_domain or service.domain
        service.last_seen = newest.last_seen
        dependencies = {d.target: d for d in service.dependencies}
        for target, metrics in targets.items():
            dep = dependencies.get(target) or Dependency(source=service_name, target=target)
            dep.declared = True  # the SDK names it, even if traces showed it first
            if metrics.get("latency_ms") is not None:
                dep.avg_latency_ms = float(metrics["latency_ms"])
            if metrics.get("error_rate") is not None:
                dep.error_rate = float(metrics["error_rate"])
            dependencies[target] = dep
        service.dependencies = list(dependencies.values())
        await storage.save_service(service)
        known[service_name] = state

    async def _write_operations(
        self,
        tenant_id: str,
        service_name: str,
        operations: Mapping[OperationKey, OperationActivity],
        snapshot: Mapping[tuple[str, str], dict[str, float]],
    ) -> None:
        known = self._operations.setdefault(tenant_id, {})
        changed = []
        for key, entry in operations.items():
            name = key.operation_name or ""
            values = with_server_values(snapshot.get((service_name, name))) or {}
            state = (
                _minute(entry.last_seen),
                values.get("throughput_rpm"), values.get("latency_p99_ms"),
                values.get("latency_p50_ms"), values.get("error_rate"),
            )
            if known.get((service_name, name)) != state:
                changed.append((name, entry, values, state))
        if not changed:
            return  # nothing to write, so no need to read the rows either
        existing = {op.name: op for op in await storage.get_operations(service_name)}
        for name, entry, values, state in changed:
            operation = existing.get(name) or Operation(name=name, service_name=service_name)
            operation.last_seen = entry.last_seen
            for column in ("throughput_rpm", "latency_p99_ms", "latency_p50_ms", "error_rate"):
                if values.get(column) is not None:
                    setattr(operation, column, float(values[column]))
            await storage.save_operation(operation)
            known[(service_name, name)] = state


derive_pass = DerivePass()
