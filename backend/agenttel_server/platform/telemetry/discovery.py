"""Service and operation auto-discovery from telemetry."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from agenttel_server.data.storage import storage
from agenttel_server.models.service import NON_ENTRY_SPAN_KINDS, Dependency, Operation, Service
from agenttel_server.platform.telemetry.server_values import with_server_values

logger = logging.getLogger(__name__)


class ServiceDiscovery:
    """Auto-discovers services and operations from ingested telemetry."""

    async def discover_service(self, service_name: str, span: dict[str, object]) -> Service:
        """Create or update a service from span data."""
        attrs = span.get("attributes", {})
        team = None
        domain = None
        tier = "standard"
        if isinstance(attrs, dict):
            tier = str(attrs.get("agenttel.topology.tier", "standard"))
            team_val = attrs.get("agenttel.topology.team")
            domain_val = attrs.get("agenttel.topology.domain")
            if team_val is not None:
                team = str(team_val)
            if domain_val is not None:
                domain = str(domain_val)

        existing = await storage.get_service(service_name)
        if existing:
            existing.last_seen = datetime.now(timezone.utc)
            # Update team/domain if newly provided
            if team and not existing.team:
                existing.team = team
            if domain and not existing.domain:
                existing.domain = domain
            await storage.save_service(existing)
            return existing

        service = Service(
            name=service_name,
            tier=tier,
            team=team,
            domain=domain,
            first_seen=datetime.now(timezone.utc),
            last_seen=datetime.now(timezone.utc),
        )
        await storage.save_service(service)
        logger.info("Discovered new service: %s (tier: %s, team: %s)", service_name, tier, team)
        return service

    async def discover_operation(
        self, service_name: str, operation_name: str, span: dict[str, object]
    ) -> Operation:
        """Create or update an operation from span data."""
        ops = await storage.get_operations(service_name)
        existing = next((o for o in ops if o.name == operation_name), None)
        kind = str(span.get("span_kind") or "")

        if existing:
            existing.last_seen = datetime.now(timezone.utc)
            # Record a kind it didn't have; an entry kind replaces a non-entry one
            # (a request reached the service under this name after all).
            if kind and (not existing.span_kind or (not existing.is_entry and kind not in NON_ENTRY_SPAN_KINDS)):
                existing.span_kind = kind
            # Sync latest metrics from the metrics table into operation columns
            # so that queries against the operations table reflect real values.
            metrics = with_server_values(await storage.get_metrics(service_name, operation_name))
            if metrics:
                if "throughput_rpm" in metrics:
                    existing.throughput_rpm = float(metrics["throughput_rpm"])
                if "latency_p99_ms" in metrics:
                    existing.latency_p99_ms = float(metrics["latency_p99_ms"])
                if "latency_p50_ms" in metrics:
                    existing.latency_p50_ms = float(metrics["latency_p50_ms"])
                if "error_rate" in metrics:
                    existing.error_rate = float(metrics["error_rate"])
            await storage.save_operation(existing)
            return existing

        # Extract decision attributes from span
        attrs = span.get("attributes", {})
        retryable = False
        idempotent = False
        fallback_available = False
        escalation_level = "standard"
        runbook_url = None
        if isinstance(attrs, dict):
            if attrs.get("agenttel.decision.retryable"):
                retryable = bool(attrs["agenttel.decision.retryable"])
            if attrs.get("agenttel.decision.idempotent"):
                idempotent = bool(attrs["agenttel.decision.idempotent"])
            if attrs.get("agenttel.decision.fallback"):
                fallback_available = True
            if attrs.get("agenttel.decision.escalation_level"):
                escalation_level = str(attrs["agenttel.decision.escalation_level"])
            if attrs.get("agenttel.decision.runbook_url"):
                runbook_url = str(attrs["agenttel.decision.runbook_url"])

        operation = Operation(
            name=operation_name,
            service_name=service_name,
            last_seen=datetime.now(timezone.utc),
            retryable=retryable,
            idempotent=idempotent,
            fallback_available=fallback_available,
            escalation_level=escalation_level,
            runbook_url=runbook_url,
            span_kind=kind,
        )
        await storage.save_operation(operation)
        logger.info("Discovered operation: %s/%s", service_name, operation_name)
        return operation

    async def discover_dependency(
        self, source: str, target: str, span: dict[str, object]
    ) -> Dependency:
        """Record a dependency relationship between services."""
        dep = Dependency(source=source, target=target)

        # Update service dependencies
        svc = await storage.get_service(source)
        if svc and not any(d.target == target for d in svc.dependencies):
            svc.dependencies.append(dep)
            await storage.save_service(svc)
            logger.info("Discovered dependency: %s -> %s", source, target)

        return dep


# Singleton
service_discovery = ServiceDiscovery()
