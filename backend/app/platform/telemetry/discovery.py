"""Service and operation auto-discovery from telemetry."""

from __future__ import annotations

import logging
from datetime import datetime, timezone

from app.data.storage import storage
from app.models.service import Dependency, Operation, Service

logger = logging.getLogger(__name__)


class ServiceDiscovery:
    """Auto-discovers services and operations from ingested telemetry."""

    async def discover_service(self, service_name: str, span: dict[str, object]) -> Service:
        """Create or update a service from span data."""
        existing = await storage.get_service(service_name)
        if existing:
            existing.last_seen = datetime.now(timezone.utc)
            await storage.save_service(existing)
            return existing

        attrs = span.get("attributes", {})
        tier = "standard"
        if isinstance(attrs, dict):
            tier = str(attrs.get("agenttel.topology.tier", "standard"))

        service = Service(
            name=service_name,
            tier=tier,
            first_seen=datetime.now(timezone.utc),
            last_seen=datetime.now(timezone.utc),
        )
        await storage.save_service(service)
        logger.info("Discovered new service: %s (tier: %s)", service_name, tier)
        return service

    async def discover_operation(
        self, service_name: str, operation_name: str, span: dict[str, object]
    ) -> Operation:
        """Create or update an operation from span data."""
        ops = await storage.get_operations(service_name)
        existing = next((o for o in ops if o.name == operation_name), None)

        if existing:
            existing.last_seen = datetime.now(timezone.utc)
            await storage.save_operation(existing)
            return existing

        operation = Operation(
            name=operation_name,
            service_name=service_name,
            last_seen=datetime.now(timezone.utc),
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
            logger.info("Discovered dependency: %s → %s", source, target)

        return dep


# Singleton
service_discovery = ServiceDiscovery()
