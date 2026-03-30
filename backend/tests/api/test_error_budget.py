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


@pytest.mark.anyio
async def test_what_if_returns_response(client: AsyncClient):
    """POST what-if with valid body returns a forecast response."""
    resp = await client.post(
        "/api/error-budget/what-if",
        json={"service": "checkout-service", "assumed_error_rate": 0.01},
    )
    # what-if endpoint works even without agent running (uses defaults)
    assert resp.status_code == 200
    body = resp.json()
    assert body["error"] is None
    data = body["data"]
    assert data["service"] == "checkout-service"
    assert data["assumed_error_rate"] == 0.01
    assert "current_budget_remaining" in data


@pytest.mark.anyio
async def test_what_if_invalid_body_returns_422(client: AsyncClient):
    """POST what-if with missing required fields returns 422."""
    resp = await client.post(
        "/api/error-budget/what-if",
        json={},
    )
    assert resp.status_code == 422


@pytest.mark.anyio
async def test_forecast_returns_response(client: AsyncClient):
    """GET forecast for a service returns 200 or 404 depending on agent state."""
    resp = await client.get("/api/error-budget/services/checkout-service/forecast")
    assert resp.status_code in (200, 404)
    body = resp.json()
    if resp.status_code == 200:
        assert body["error"] is None
        assert body["data"]["service"] == "checkout-service"
    elif resp.status_code == 404:
        assert "not found" in body.get("detail", "").lower()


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
