"""The health probes with the database and Redis up or down.

    /health          tell a person: 503 "degraded" when the database or a configured Redis doesn't answer
    /health/ready    send me traffic: 503 only when the database doesn't answer
    /health/live     restart me: 200 while the process serves
    /api/health/detail  "degraded" while a configured Redis doesn't answer, for every caller

"Configured" means a Redis client is kept (REDIS_URL set and usable), not that the setting is set: the
tests set REDIS_URL for apps that never connect.
"""

from __future__ import annotations

import asyncio
import socket
import time
from unittest.mock import MagicMock, patch

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

from agenttel_server import main
from agenttel_server.auth import dependencies
from agenttel_server.auth.models import Role
from agenttel_server.config import settings
from agenttel_server.platform import redis_client as redis_client_module
from agenttel_server.platform.redis_client import RedisClient, build_client
from agenttel_server.platform.roles import parse_roles

pytestmark = pytest.mark.timeout(30)


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


def _use(monkeypatch, rc: RedisClient) -> RedisClient:
    monkeypatch.setattr(main, "redis_client", rc)
    monkeypatch.setattr(redis_client_module, "redis_client", rc)
    return rc


@pytest.fixture
async def redis_down(monkeypatch):
    rc = RedisClient()
    assert await rc.initialize(f"redis://127.0.0.1:{_closed_port()}/0") is False
    yield _use(monkeypatch, rc)
    await rc.close()


@pytest.fixture
async def redis_up(monkeypatch):
    rc = RedisClient()
    assert await rc.initialize(settings.redis_url) is True
    yield _use(monkeypatch, rc)
    await rc.close()


@pytest.fixture
def no_redis(monkeypatch):
    return _use(monkeypatch, RedisClient())


@pytest.fixture
async def redis_silent(monkeypatch):
    """A Redis address that accepts connections and never replies (paused, or a proxy with nothing behind)."""
    async def hold(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.read(-1)
        writer.close()

    server = await asyncio.start_server(hold, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    rc = RedisClient()
    rc._client = build_client(f"redis://127.0.0.1:{port}/0")  # as initialize keeps it when PING gets no answer
    yield _use(monkeypatch, rc)
    await rc.close()
    server.close()


def _app(roles: str) -> FastAPI:
    if roles == "all":
        return main.app
    app = FastAPI()
    main.mount_routes(app, parse_roles(roles))
    return app


async def _get(path: str, roles: str = "all"):
    async with AsyncClient(transport=ASGITransport(app=_app(roles)), base_url="http://test") as client:
        return await client.get(path)


@pytest.mark.parametrize("roles", ["all", "api,worker"])
async def test_health_is_503_degraded_while_a_configured_redis_doesnt_answer(redis_down, roles):
    response = await _get("/health", roles)
    assert response.status_code == 503
    body = response.json()
    assert body["status"] == "degraded"
    assert body["uptime_seconds"] >= 0
    assert "redis" not in body and "database" not in body  # it doesn't say which


async def test_health_is_200_ok_with_redis_answering(redis_up):
    response = await _get("/health")
    assert (response.status_code, response.json()["status"]) == (200, "ok")


async def test_health_is_200_ok_with_no_redis_configured(no_redis, monkeypatch):
    monkeypatch.setattr(settings, "redis_url", "")
    response = await _get("/health")
    assert (response.status_code, response.json()["status"]) == (200, "ok")


async def test_health_is_503_degraded_while_the_database_doesnt_answer(no_redis):
    with patch.object(main, "storage") as storage:
        storage.db = MagicMock()
        storage.db.execute = MagicMock(side_effect=Exception("Connection refused"))
        response = await _get("/health")
    assert (response.status_code, response.json()["status"]) == (503, "degraded")


async def test_a_redis_that_never_replies_costs_the_check_about_a_second(redis_silent):
    started = time.monotonic()
    response = await _get("/health")
    took = time.monotonic() - started
    assert response.status_code == 503
    assert 0.8 < took < 2.5, took


@pytest.mark.parametrize("up", [True, False], ids=["redis up", "redis down"])
async def test_a_pool_with_every_connection_in_use_still_says_whether_redis_answers(monkeypatch, up):
    # A busy process can have all its pooled connections in use: that alone isn't an outage.
    url = settings.redis_url if up else f"redis://127.0.0.1:{_closed_port()}/0"
    rc = _use(monkeypatch, RedisClient())
    rc._client = build_client(url)
    rc._client.connection_pool.max_connections = 0  # so the pool has none to give
    try:
        assert await rc.answering() is up
        assert (await _get("/health")).status_code == (200 if up else 503)
    finally:
        await rc.close()


async def test_ready_needs_only_the_database(redis_down):
    response = await _get("/health/ready")
    assert response.status_code == 200
    body = response.json()
    assert (body["status"], body["database"], body["redis"]) == ("ready", "connected", "unavailable")


async def test_live_is_200_whatever_the_stores_say(redis_down):
    with patch.object(main, "storage") as storage:
        storage.db = MagicMock()
        storage.db.execute = MagicMock(side_effect=Exception("Connection refused"))
        response = await _get("/health/live")
    assert (response.status_code, response.json()) == (200, {"status": "ok"})


async def test_detail_is_degraded_for_every_caller_while_a_configured_redis_doesnt_answer(
        client, redis_down, memory_telemetry_store, as_role, monkeypatch, isolated_test_tenant):
    viewer = (await client.get("/api/health/detail", headers=await as_role(Role.VIEWER))).json()
    assert viewer["status"] == "degraded" and viewer["database"]["status"] == "connected"
    assert "redis" not in viewer

    monkeypatch.setattr(dependencies, "PLATFORM_TENANT", isolated_test_tenant)
    admin = (await client.get("/api/health/detail", headers=await as_role(Role.ADMIN))).json()
    assert admin["status"] == "degraded"
    assert admin["redis"] == {"status": "unavailable", "configured": True}


async def _admin_detail(client, as_role, monkeypatch, tenant) -> dict:
    monkeypatch.setattr(dependencies, "PLATFORM_TENANT", tenant)
    return (await client.get("/api/health/detail", headers=await as_role(Role.ADMIN))).json()


async def test_detail_says_configured_and_connected_with_redis_answering(
        client, memory_telemetry_store, as_role, monkeypatch, isolated_test_tenant, redis_up):
    admin = await _admin_detail(client, as_role, monkeypatch, isolated_test_tenant)
    assert admin["status"] == "ok"
    assert admin["redis"] == {"status": "connected", "configured": True}


async def test_detail_says_not_configured_when_no_client_is_kept(
        client, memory_telemetry_store, as_role, monkeypatch, isolated_test_tenant, no_redis):
    # REDIS_URL is set in the tests, for apps that never connect: what counts is the client.
    admin = await _admin_detail(client, as_role, monkeypatch, isolated_test_tenant)
    assert admin["status"] == "ok"
    assert admin["redis"] == {"status": "unavailable", "configured": False}
