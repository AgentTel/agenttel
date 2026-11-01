"""The SLO compliance report (issue #97, SLO-ISS-4).

- Tenant isolation: two tenants share a database. Each one's report (generated
  on demand, and as read back through the insights endpoint the Report tab uses)
  contains only its own services, SLOs and coverage gaps, including when both
  tenants have a service with the same name.
- Service filter: a report for one service covers only that service and isn't
  stored, so the tenant-wide report stays the one trends compare against.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient

from agenttel_server.agents.registry import agent_registry
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.data.storage import storage
from agenttel_server.main import app
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.platform.context import set_tenant_id

SHARED = "checkout"  # a service name both tenants use


@pytest.fixture
def slo_agent():
    registered_here = agent_registry.get("slo-agent") is None
    if registered_here:
        agent_registry.register(SloAgent())
    yield agent_registry.get("slo-agent")
    if registered_here:
        agent_registry.unregister("slo-agent")


async def _seed(tenant: str) -> dict:
    """A tenant with one SLO'd operation on a shared service name and one uncovered operation."""
    set_tenant_id(tenant)
    own = f"{tenant}-only"
    for name in (SHARED, own):
        await storage.save_service(Service(name=name))
    await storage.save_operation(Operation(name=f"GET /{tenant}", service_name=SHARED, throughput_rpm=10))
    await storage.save_operation(Operation(name=f"POST /{tenant}/uncovered", service_name=own, throughput_rpm=10))
    slo = SloDefinition(
        id=f"slo-{uuid.uuid4().hex[:10]}", name=f"{tenant} availability", service_name=SHARED,
        operation_name=f"GET /{tenant}", slo_type=SloType.AVAILABILITY, target=0.999,
    )
    await storage.save_slo(slo)
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.42, burn_rate=2.5))
    return {"slo_id": slo.id, "own_service": own, "operations": {f"GET /{tenant}", f"POST /{tenant}/uncovered"}}


def _client(tenant: str) -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://test", headers={"X-Test-Tenant": tenant})


def _report_names(report: dict) -> tuple[set[str], set[str], set[str]]:
    services = {s["service"] for s in report["service_breakdown"]}
    slo_ids = {r["slo_id"] for r in report["top_risks"]}
    gap_ops = {g["operation"] for g in report["coverage_gaps"]}
    return services, slo_ids, gap_ops


async def test_each_tenants_report_holds_only_its_own_data(slo_agent):
    tenant_a, tenant_b = (f"test_{uuid.uuid4().hex[:8]}" for _ in range(2))
    a, b = await _seed(tenant_a), await _seed(tenant_b)

    for tenant, own, other in ((tenant_a, a, b), (tenant_b, b, a)):
        async with _client(tenant) as client:
            resp = await client.post("/api/agents/slo-agent/generate-report")
            assert resp.status_code == 200, resp.text
            report = resp.json()["data"]

            # Read back the way the Report tab does.
            insights = (await client.get("/api/agents/slo-agent/insights")).json()["data"]
            assert insights["latest_report"]["generated_at"] == report["generated_at"]

        services, slo_ids, gap_ops = _report_names(report)
        assert report["total_slos"] == 1
        assert slo_ids == {own["slo_id"]}
        assert services == {SHARED}
        assert gap_ops == {f"POST /{tenant}/uncovered"}
        assert other["slo_id"] not in slo_ids
        assert not (gap_ops & other["operations"])


async def test_a_tenant_without_a_report_doesnt_see_anothers(slo_agent):
    tenant_a, tenant_b = (f"test_{uuid.uuid4().hex[:8]}" for _ in range(2))
    await _seed(tenant_a)
    async with _client(tenant_a) as client:
        assert (await client.post("/api/agents/slo-agent/generate-report")).status_code == 200
    async with _client(tenant_b) as client:
        insights = (await client.get("/api/agents/slo-agent/insights")).json()["data"]
    assert insights["latest_report"] is None


async def test_a_report_for_one_service(slo_agent):
    tenant = f"test_{uuid.uuid4().hex[:8]}"
    seeded = await _seed(tenant)
    other_service = seeded["own_service"]
    set_tenant_id(tenant)
    other_slo = SloDefinition(
        id=f"slo-{uuid.uuid4().hex[:10]}", name="other", service_name=other_service,
        operation_name=f"POST /{tenant}/uncovered", slo_type=SloType.LATENCY, target=300,
    )
    await storage.save_slo(other_slo)
    await storage.save_slo_budget(SloBudget(slo_id=other_slo.id, budget_remaining=0.9, burn_rate=0.5))

    async with _client(tenant) as client:
        whole = (await client.post("/api/agents/slo-agent/generate-report")).json()["data"]
        one = (await client.post("/api/agents/slo-agent/generate-report", params={"service": SHARED})).json()["data"]
        stored = (await client.get("/api/agents/slo-agent/insights")).json()["data"]["latest_report"]

    assert whole["service"] is None and whole["total_slos"] == 2
    assert one["service"] == SHARED
    assert one["total_slos"] == 1
    assert {s["service"] for s in one["service_breakdown"]} == {SHARED}
    assert {r["slo_id"] for r in one["top_risks"]} == {seeded["slo_id"]}
    assert all(g["service"] == SHARED for g in one["coverage_gaps"])
    # The tenant-wide report is still the stored one.
    assert stored["generated_at"] == whole["generated_at"]


async def test_no_slos_is_a_clear_404(slo_agent):
    tenant = f"test_{uuid.uuid4().hex[:8]}"
    async with _client(tenant) as client:
        resp = await client.post("/api/agents/slo-agent/generate-report")
        filtered = await client.post("/api/agents/slo-agent/generate-report", params={"service": "nope"})
    assert resp.status_code == 404 and "accept a proposal" in resp.json()["detail"]
    assert filtered.status_code == 404 and "nope" in filtered.json()["detail"]
