"""Query engine — provides query API for agents."""

from __future__ import annotations

from app.data.storage import storage
from app.models.service import Operation, Service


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
        return await storage.get_metrics(service_name, operation_name)

    async def get_service_health(self, service_name: str) -> dict[str, object]:
        """Aggregate health across all operations for a service."""
        ops = await storage.get_operations(service_name)
        if not ops:
            return {"status": "unknown", "operations": 0}

        total_error = 0.0
        max_p99 = 0.0
        for op in ops:
            metrics = await storage.get_metrics(service_name, op.name)
            if metrics:
                total_error += metrics.get("error_rate", 0)
                max_p99 = max(max_p99, metrics.get("latency_p99_ms", 0))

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
            "max_p99_ms": round(max_p99, 1),
        }


# Singleton
query_engine = QueryEngine()
