"""The demo's failure injection and clear touch only the current tenant (#150).

Demo tenants share the PayFlow service names, so an UPDATE on dependencies
by (source, target) alone rewrote every tenant's rows.
"""

from __future__ import annotations

import uuid

from agenttel_server.data.storage import storage
from agenttel_server.demo.seed import clear_failure, inject_failure
from agenttel_server.models.service import Dependency, Service
from agenttel_server.platform.context import set_tenant_id

SOURCE, TARGET = "web-gateway", "redis-cluster"


async def _dependency(latency_ms: float) -> None:
    await storage.save_service(Service(
        name=SOURCE, tier="critical",
        dependencies=[Dependency(source=SOURCE, target=TARGET, avg_latency_ms=latency_ms, error_rate=0.5)],
    ))


async def _latency() -> float:
    service = await storage.get_service(SOURCE)
    return next(d.avg_latency_ms for d in service.dependencies if d.target == TARGET)


async def test_clearing_a_failure_leaves_other_tenants_alone(isolated_test_tenant):
    other = f"test_{uuid.uuid4().hex[:8]}"
    set_tenant_id(other)
    await _dependency(999.0)
    set_tenant_id(isolated_test_tenant)
    await _dependency(999.0)

    await clear_failure()

    assert await _latency() == 0.9  # this tenant's baseline restored
    set_tenant_id(other)
    assert await _latency() == 999.0
    set_tenant_id(isolated_test_tenant)


async def test_injecting_a_failure_leaves_other_tenants_alone(isolated_test_tenant):
    other = f"test_{uuid.uuid4().hex[:8]}"
    set_tenant_id(other)
    await _dependency(0.9)
    set_tenant_id(isolated_test_tenant)
    await _dependency(0.9)

    await inject_failure("dependency_degradation")

    set_tenant_id(other)
    assert await _latency() == 0.9
    set_tenant_id(isolated_test_tenant)
