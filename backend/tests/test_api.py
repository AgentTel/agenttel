"""API endpoint tests."""

from __future__ import annotations

import pytest
from httpx import AsyncClient


@pytest.mark.asyncio
async def test_health(client: AsyncClient):
    response = await client.get("/health")
    assert response.status_code == 200
    data = response.json()
    assert data["status"] == "ok"
    assert "uptime_seconds" in data
    # Detailed diagnostics moved to /api/health/detail (auth required)
    assert "database" not in data


@pytest.mark.asyncio
async def test_list_agents(client: AsyncClient):
    response = await client.get("/api/agents")
    assert response.status_code == 200
    data = response.json()
    assert data["error"] is None
    assert isinstance(data["data"], list)


@pytest.mark.asyncio
async def test_list_services_empty(client: AsyncClient):
    response = await client.get("/api/services")
    assert response.status_code == 200
    assert response.json()["data"] == []








@pytest.mark.asyncio
async def test_list_approvals_empty(client: AsyncClient):
    response = await client.get("/api/approvals")
    assert response.status_code == 200
    assert response.json()["data"] == []


@pytest.mark.asyncio
async def test_list_audit_empty(client: AsyncClient):
    response = await client.get("/api/audit")
    assert response.status_code == 200
    assert response.json()["data"] == []


@pytest.mark.asyncio
async def test_get_agent_not_found(client: AsyncClient):
    response = await client.get("/api/agents/nonexistent")
    assert response.status_code == 404
