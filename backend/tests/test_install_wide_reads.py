"""The install's own numbers are for the platform admin, and no answer carries an exception's text.

    GET /api/health/detail
        any signed-in user ──▶ status, version, history_from, each store's status and backend
        the platform admin ──▶ that, plus table counts, tenants, agents, LLM, ingestion, plugins
    GET /api/ingest/stats ──▶ the platform admin only
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from agenttel_server.auth import dependencies
from agenttel_server.auth.models import Role
from agenttel_server.models.telemetry_store import StoreHealth

URL = "/api/health/detail"
SECRET = "connection to clickhouse-1 refused"
INSTALL_WIDE = {"redis", "tenants", "agents", "llm", "scheduler", "ingestion", "plugins"}


@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR, Role.ADMIN])
async def test_a_tenants_user_sees_the_status_and_not_the_install(client: AsyncClient, memory_telemetry_store, as_role, role):
    body = (await client.get(URL, headers=await as_role(role))).json()

    assert not INSTALL_WIDE & set(body)
    assert set(body["database"]) == {"status", "backend"}
    assert set(body["telemetry_store"]) == {"status", "backend"}
    assert body["version"]
    assert body["status"] in ("ok", "degraded")
    assert "history_from" in body


async def test_the_platform_admin_sees_the_install(client: AsyncClient, memory_telemetry_store, as_role, monkeypatch, isolated_test_tenant):
    monkeypatch.setattr(dependencies, "PLATFORM_TENANT", isolated_test_tenant)
    body = (await client.get(URL, headers=await as_role(Role.ADMIN))).json()

    assert set(body) >= INSTALL_WIDE
    assert "table_counts" in body["database"]
    assert isinstance(body["tenants"]["count"], int)


@pytest.mark.parametrize("platform_admin", [False, True])
async def test_no_answer_carries_an_exceptions_text(
    client: AsyncClient, memory_telemetry_store, as_role, monkeypatch, isolated_test_tenant, caplog, platform_admin,
):
    if platform_admin:
        monkeypatch.setattr(dependencies, "PLATFORM_TENANT", isolated_test_tenant)

    async def unhealthy():
        return StoreHealth(ok=False, backend="clickhouse", detail=SECRET)

    monkeypatch.setattr(memory_telemetry_store, "health", unhealthy)
    resp = await client.get(URL, headers=await as_role(Role.ADMIN))
    assert SECRET not in resp.text
    assert resp.json()["telemetry_store"]["status"] == "unavailable"
    assert any(SECRET in r.getMessage() for r in caplog.records if r.name == "agenttel_server.api.health")

    async def raises():
        raise RuntimeError(SECRET)

    monkeypatch.setattr(memory_telemetry_store, "health", raises)
    caplog.clear()
    resp = await client.get(URL, headers=await as_role(Role.ADMIN))
    assert SECRET not in resp.text
    assert resp.json()["telemetry_store"]["status"] == "unavailable"
    assert any(r.exc_info for r in caplog.records if r.name == "agenttel_server.api.health")


async def test_the_platform_admins_killswitch_has_no_providers_error_text(
    client: AsyncClient, memory_telemetry_store, as_role, monkeypatch, isolated_test_tenant,
):
    from agenttel_server.platform.llm.killswitch import get_killswitch

    monkeypatch.setattr(dependencies, "PLATFORM_TENANT", isolated_test_tenant)
    monkeypatch.setattr(get_killswitch(), "_reason", SECRET)
    resp = await client.get(URL, headers=await as_role(Role.ADMIN))
    assert SECRET not in resp.text
    assert set(resp.json()["llm"]["killswitch"]) == {"disabled", "disabled_at"}


@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR, Role.ADMIN])
async def test_a_tenants_user_cant_read_the_install_wide_ingest_stats(client: AsyncClient, as_role, role):
    resp = await client.get("/api/ingest/stats", headers=await as_role(role))
    assert resp.status_code == 403
    assert resp.json()["error"] == {"code": "forbidden_role", "message": "Requires role: platform admin"}


async def test_the_platform_admin_can_read_the_install_wide_ingest_stats(
    client: AsyncClient, as_role, monkeypatch, isolated_test_tenant,
):
    monkeypatch.setattr(dependencies, "PLATFORM_TENANT", isolated_test_tenant)
    resp = await client.get("/api/ingest/stats", headers=await as_role(Role.ADMIN))
    assert resp.status_code == 200
    assert "table_row_counts" in resp.json()["data"]["storage"]


DIAGNOSTICS = "/api/diagnostics/ingestion"


@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR, Role.ADMIN])
async def test_ingestion_diagnostics_give_a_tenants_user_their_own_numbers(
    client: AsyncClient, as_role, isolated_test_tenant, role,
):
    from agenttel_server.platform.ingest_stats import ingest_stats

    await ingest_stats.record_spans(count=7, errors=1, tenant_id=isolated_test_tenant)
    await ingest_stats.record_spans(count=4242, tenant_id=f"{isolated_test_tenant}-other")

    resp = await client.get(DIAGNOSTICS, headers=await as_role(role))
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]

    assert set(data["storage"]) == {"backend"}
    assert data["ingestion"]["spans"]["total"] == 7
    assert data["ingestion"]["spans"]["errors"] == 1
    assert not {"uptime_seconds", "redis_backed", "last_ingest_at"} & set(data["ingestion"])
    assert "4242" not in resp.text


async def test_ingestion_diagnostics_give_the_platform_admin_the_install(
    client: AsyncClient, as_role, monkeypatch, isolated_test_tenant,
):
    monkeypatch.setattr(dependencies, "PLATFORM_TENANT", isolated_test_tenant)
    data = (await client.get(DIAGNOSTICS, headers=await as_role(Role.ADMIN))).json()["data"]

    assert "table_sizes" in data["storage"]
    assert "uptime_seconds" in data["ingestion"]
