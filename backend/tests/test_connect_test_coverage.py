"""The Connect page's cURL test sends one span, GET /agenttel-test, and no SLO could cover it.

    GET /agenttel-test ──▶ left out of what the SLO agent's page counts (/api/agents/slo-agent/insights)
                       ──▶ left out of the feed's gaps (/api/feed)

Before, an app with three operations read "0 of 4 operations have an SLO" after the test.
"""

from __future__ import annotations

import uuid

from httpx import AsyncClient

from agenttel_server.agents.slo import SloAgent
from agenttel_server.api.agents import _slo_agent_insights
from agenttel_server.data.storage import storage
from agenttel_server.models import service as service_models
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloDefinition, SloType

TEST_SPAN = "GET /agenttel-test"


async def _service(*operations: str) -> str:
    name = f"items-{uuid.uuid4().hex[:8]}"
    await storage.save_service(Service(name=name, tier="standard"))
    for operation in operations:
        await storage.save_operation(Operation(name=operation, service_name=name))
    return name


async def _coverage(service: str) -> tuple[list[str], float]:
    insights = await _slo_agent_insights(SloAgent())
    [entry] = [c for c in insights["coverage"] if c["service_name"] == service]
    return sorted(op["name"] for op in entry["operations"]), entry["coverage_pct"]


def test_the_name_is_the_one_the_connect_page_sends():
    """otlp-snippets.test.ts asserts the same text."""
    assert getattr(service_models, "TEST_OPERATION", None) == TEST_SPAN


async def test_the_slo_agents_coverage_leaves_the_test_out():
    before = (await _slo_agent_insights(SloAgent()))["summary"]
    real = ["DELETE /items/{item_id}", "GET /items", "GET /items/{item_id}"]
    service = await _service(TEST_SPAN, *real)
    await storage.save_slo(SloDefinition(
        id=str(uuid.uuid4()), name="n", service_name=service, operation_name="GET /items", slo_type=SloType.AVAILABILITY, target=0.99,
    ))

    assert await _coverage(service) == (real, 33.3)
    after = (await _slo_agent_insights(SloAgent()))["summary"]
    assert [after[k] - before[k] for k in ("total_services", "total_operations", "covered_operations", "uncovered_operations")] == [1, 3, 1, 2]


async def test_a_service_with_only_the_test_has_nothing_to_cover():
    assert await _coverage(await _service(TEST_SPAN)) == ([], 0)


async def test_the_feeds_gaps_leave_the_test_out(client: AsyncClient, monkeypatch):
    """From a service read with its operations, which the list of services comes without today."""
    service = f"items-{uuid.uuid4().hex[:8]}"
    operations = [Operation(name=name, service_name=service) for name in (TEST_SPAN, "GET /items")]

    async def with_operations(*_args, **_kwargs):
        return [Service(name=service, tier="standard", operations=operations)]

    monkeypatch.setattr(storage, "list_services", with_operations)

    gaps = (await client.get("/api/feed")).json()["data"]["coverageGaps"]

    [gap] = [g for g in gaps if g["service_name"] == service]
    assert (gap["uncovered_operations"], gap["total_operations"]) == (["GET /items"], 1)
