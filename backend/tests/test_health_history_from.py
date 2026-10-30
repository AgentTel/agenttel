"""``history_from`` on GET /api/health/detail: when the caller's telemetry history starts."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient

from agenttel_server.auth.models import Role
from agenttel_server.platform.telemetry_store import TelemetryStoreUnavailableError
from tests.sli_traffic import write_traffic

URL = "/api/health/detail"
SECRET = "connection to clickhouse-1 refused"


async def _history_from(client: AsyncClient, headers: dict | None = None):
    resp = await client.get(URL, headers=headers)
    assert resp.status_code == 200, resp.text
    return resp.json()["history_from"]


async def test_null_while_the_store_has_nothing(client: AsyncClient, memory_telemetry_store):
    assert await _history_from(client) is None


async def test_the_start_of_the_callers_history_in_utc(client: AsyncClient, memory_telemetry_store):
    now = datetime.now(timezone.utc)
    oldest = now - timedelta(days=3)
    await write_traffic(memory_telemetry_store, "checkout", "POST /pay", requests=5, at=oldest)
    await write_traffic(memory_telemetry_store, "checkout", "POST /pay", requests=5, at=now)

    found = await _history_from(client)

    assert found.endswith("+00:00")
    assert datetime.fromisoformat(found) == oldest


async def test_another_tenants_history_isnt_the_callers(client: AsyncClient, memory_telemetry_store):
    span_time = datetime.now(timezone.utc) - timedelta(days=3)
    await write_traffic(memory_telemetry_store, "checkout", "POST /pay", requests=5, at=span_time, tenant_id="someone-else")
    assert await _history_from(client) is None


async def test_null_when_the_store_cant_answer(client: AsyncClient, memory_telemetry_store, monkeypatch, caplog):
    async def down(tenant_id):
        raise TelemetryStoreUnavailableError(SECRET)

    monkeypatch.setattr(memory_telemetry_store, "history_start", down)

    resp = await client.get(URL)

    assert resp.status_code == 200
    assert resp.json()["history_from"] is None
    assert SECRET not in resp.text
    assert any(r.levelname == "WARNING" and r.exc_info for r in caplog.records if r.name == "agenttel_server.api.health")


async def test_null_when_the_store_is_down(client: AsyncClient, memory_telemetry_store):
    memory_telemetry_store.available = False
    assert await _history_from(client) is None


@pytest.mark.parametrize("role", [Role.VIEWER, Role.OPERATOR, Role.ADMIN])
async def test_any_signed_in_user_can_read_it(client: AsyncClient, memory_telemetry_store, as_role, role):
    at = datetime.now(timezone.utc) - timedelta(days=1)
    await write_traffic(memory_telemetry_store, "checkout", "POST /pay", requests=5, at=at)
    assert datetime.fromisoformat(await _history_from(client, await as_role(role))) == at


async def test_signing_in_is_required(client: AsyncClient, as_role):
    await as_role(Role.VIEWER)  # turns auth on
    assert (await client.get(URL)).status_code == 401
