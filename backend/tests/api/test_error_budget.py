"""Tests for error budget API endpoints."""

from __future__ import annotations

import pytest
from httpx import AsyncClient


@pytest.mark.anyio
async def test_freeze_returns_200_or_404(client: AsyncClient):
    """POST freeze for a service returns 200 (success) or 404 (agent not running)."""
    resp = await client.post(
        "/api/error-budget/services/checkout-service/freeze",
        json={"initiated_by": "test-user", "note": "testing freeze"},
    )
    assert resp.status_code in (200, 404, 409)
    body = resp.json()
    if resp.status_code == 200:
        assert body["error"] is None
        assert body["data"]["service"] == "checkout-service"
        assert body["data"]["frozen"] is True
    elif resp.status_code == 404:
        assert "not found" in body.get("detail", "").lower()


@pytest.mark.anyio
async def test_unfreeze_returns_200_or_404(client: AsyncClient):
    """POST unfreeze for a service returns 200 (success) or 404 (agent not running)."""
    resp = await client.post(
        "/api/error-budget/services/checkout-service/unfreeze",
        json={"initiated_by": "test-user", "note": "testing unfreeze"},
    )
    assert resp.status_code in (200, 404)
    body = resp.json()
    if resp.status_code == 200:
        assert body["error"] is None
        assert body["data"]["service"] == "checkout-service"
        assert body["data"]["frozen"] is False
    elif resp.status_code == 404:
        assert "not found" in body.get("detail", "").lower()


async def _measured(service: str = "checkout-service", remaining: float = 0.6, burn: float = 2.0, firing: bool = False) -> None:
    """An availability SLO on ``service`` with a measured budget."""
    import uuid

    from agenttel_server.data.storage import storage
    from agenttel_server.models.slo import SloBudget, SloDefinition, SloType

    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{service}-availability", service_name=service,
        slo_type=SloType.AVAILABILITY, target=0.999,
    )
    await storage.save_slo(slo)
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=remaining, burn_rate=burn,
        firing_alert={"severity": "medium", "long_burn_rate": burn} if firing else None,
    ))


@pytest.mark.anyio
async def test_what_if_returns_response(client: AsyncClient):
    """POST what-if computes from the service's measured budget."""
    await _measured()
    resp = await client.post(
        "/api/error-budget/what-if",
        json={"service": "checkout-service", "assumed_error_rate": 0.01},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["error"] is None
    data = body["data"]
    assert data["service"] == "checkout-service"
    assert data["assumed_error_rate"] == 0.01
    assert data["current_budget_remaining"] == 0.6
    assert data["current_burn_rate"] == 2.0
    assert data["current_error_rate"] == pytest.approx(0.002)  # 2x the 0.1 % allowed


@pytest.mark.anyio
async def test_what_if_and_forecast_need_a_measured_budget(client: AsyncClient):
    """No made-up 50 % budget: a service with no measured SLO is a 404."""
    what_if = await client.post("/api/error-budget/what-if", json={"service": "nobody", "assumed_error_rate": 0.01})
    forecast = await client.get("/api/error-budget/services/nobody/forecast")
    assert what_if.status_code == 404 and forecast.status_code == 404


@pytest.mark.anyio
async def test_what_if_invalid_body_returns_422(client: AsyncClient):
    """POST what-if with missing required fields returns 422."""
    resp = await client.post(
        "/api/error-budget/what-if",
        json={},
    )
    assert resp.status_code == 422


@pytest.mark.anyio
async def test_forecast_returns_response(client: AsyncClient, memory_telemetry_store):
    """GET forecast projects what runs out soonest, at its firing row's rate."""
    await _measured(remaining=0.5, burn=2.0, firing=True)
    resp = await client.get("/api/error-budget/services/checkout-service/forecast")
    assert resp.status_code == 200
    body = resp.json()
    assert body["error"] is None
    assert body["data"]["service"] == "checkout-service"
    assert body["data"]["burn_rate_current"] == 2.0
    # Half a 30-day budget at 2x lasts 7.5 days
    assert body["data"]["hours_to_exhaustion"] == pytest.approx(0.5 * 30 * 24 / 2.0, rel=0.01)
    assert body["data"]["slo_name"] == "checkout-service-availability"


@pytest.mark.anyio
async def test_forecast_doesnt_project_one_hours_burn(client: AsyncClient, memory_telemetry_store):
    """No burn row firing: a last hour at 2x on half a budget isn't "runs out in 7.5 days"."""
    await _measured(remaining=0.5, burn=2.0)
    data = (await client.get("/api/error-budget/services/checkout-service/forecast")).json()["data"]
    assert data["hours_to_exhaustion"] is None and data["is_critical"] is False


@pytest.mark.anyio
async def test_attribution_treemap_returns_response(client: AsyncClient):
    """GET treemap returns 200 or 404 depending on agent state."""
    resp = await client.get("/api/error-budget/attribution/treemap")
    assert resp.status_code in (200, 404)
    body = resp.json()
    if resp.status_code == 200:
        assert body["error"] is None
        data = body["data"]
        assert "nodes" in data
        assert "total_burn" in data
        assert "total_operations" in data


@pytest.mark.anyio
async def test_freeze_unknown_service(client: AsyncClient):
    """POST freeze for a nonexistent service returns 200 or 404.

    If the agent is running, freeze succeeds even for unknown services
    (the service name is just stored in memory). If the agent is not
    running, 404 is returned.
    """
    resp = await client.post(
        "/api/error-budget/services/does-not-exist-xyz/freeze",
        json={"initiated_by": "test-user", "note": "unknown service freeze"},
    )
    assert resp.status_code in (200, 404)
    body = resp.json()
    if resp.status_code == 200:
        assert body["data"]["service"] == "does-not-exist-xyz"
        assert body["data"]["frozen"] is True


@pytest.mark.anyio
async def test_what_if_negative_error_rate(client: AsyncClient):
    """POST what-if with negative error_rate still returns a response.

    The endpoint does not explicitly validate negative values, so it
    should return 200 with computed (possibly unusual) results, or 422
    if validation is added later.
    """
    await _measured()
    resp = await client.post(
        "/api/error-budget/what-if",
        json={"service": "checkout-service", "assumed_error_rate": -0.05},
    )
    # Accept either 200 (no validation) or 422 (validation added)
    assert resp.status_code in (200, 422)
    if resp.status_code == 200:
        body = resp.json()
        assert body["error"] is None
        assert body["data"]["assumed_error_rate"] == -0.05


@pytest.mark.anyio
async def test_what_if_without_a_rate_models_the_current_one(client: AsyncClient):
    """The Forecasting tab starts its slider at the service's current error rate."""
    await _measured()
    resp = await client.post("/api/error-budget/what-if", json={"service": "checkout-service"})
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["assumed_error_rate"] == pytest.approx(0.002)
    assert data["projected_burn_rate"] == pytest.approx(2.0)


@pytest.mark.anyio
async def test_what_if_at_zero_errors_never_runs_out(client: AsyncClient):
    """No burn means no exhaustion: null, not an infinity JSON can't carry (it was a 500)."""
    await _measured()
    resp = await client.post("/api/error-budget/what-if", json={"service": "checkout-service", "assumed_error_rate": 0})
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["projected_exhaustion_hours"] is None
    assert data["projected_exhaustion_days"] is None
