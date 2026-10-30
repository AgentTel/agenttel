"""``first_run`` on GET /api/auth/status: public, a boolean, and only the install's own tenant counts."""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timezone

import pytest
from httpx import AsyncClient

from agenttel_server.api import auth
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Service
from agenttel_server.platform.context import get_tenant_id, set_tenant_id

URL = "/api/auth/status"
SECRET = "connection to 10.0.0.5 refused"


@pytest.fixture(autouse=True)
def install_tenant(monkeypatch) -> str:
    """A tenant no other test has written to stands in for the install's own, with nothing cached."""
    tenant = f"install_{uuid.uuid4().hex[:8]}"
    monkeypatch.setattr(auth, "PLATFORM_TENANT", tenant)
    monkeypatch.setattr(auth, "_first_run_cache", None)
    return tenant


async def _save_service(tenant: str, *, seen: bool = True) -> None:
    caller = get_tenant_id()
    set_tenant_id(tenant)
    try:
        await storage.save_service(Service(name="checkout", first_seen=datetime.now(timezone.utc) if seen else None))
    finally:
        set_tenant_id(caller)


async def _first_run(client: AsyncClient):
    auth._first_run_cache = None
    resp = await client.get(URL)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]["first_run"]


async def test_true_until_a_service_has_been_seen_then_false(client: AsyncClient, install_tenant):
    assert await _first_run(client) is True
    await _save_service(install_tenant)
    assert await _first_run(client) is False


async def test_a_service_nothing_has_sent_from_is_still_a_first_run(client: AsyncClient, install_tenant):
    await _save_service(install_tenant, seen=False)
    assert await _first_run(client) is True


async def test_public_and_a_boolean_with_no_counts_or_names(client: AsyncClient, install_tenant, monkeypatch):
    await _save_service(install_tenant)
    monkeypatch.setattr(settings, "auth_enabled", True)

    resp = await client.get(URL)  # no credentials

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert set(data) == {"auth_enabled", "signup_enabled", "read_only_demo", "quickstart_url", "first_run"}
    assert data["first_run"] is False
    assert "checkout" not in resp.text


async def test_another_tenants_services_tell_it_nothing(client: AsyncClient, isolated_test_tenant):
    # The caller's own tenant (the client sends it) has a service, the install's hasn't.
    await _save_service(isolated_test_tenant)
    assert await _first_run(client) is True


async def test_the_install_having_data_says_false_to_a_caller_from_an_empty_tenant(
    client: AsyncClient, install_tenant,
):
    await _save_service(install_tenant)
    assert await _first_run(client) is False  # the client's own tenant has nothing


async def test_the_callers_tenant_is_put_back(install_tenant):
    set_tenant_id("the-caller")
    await auth._first_run()
    assert get_tenant_id() == "the-caller"


async def test_a_read_only_demo_is_never_a_first_run_and_reads_nothing(client: AsyncClient, monkeypatch):
    async def must_not_read():
        raise AssertionError("read in a read-only demo")

    monkeypatch.setattr(storage, "service_sightings", must_not_read)
    monkeypatch.setattr(settings, "read_only_demo", True)
    assert await _first_run(client) is False


async def test_a_failed_read_is_false_and_never_fails_the_endpoint(client: AsyncClient, monkeypatch, caplog):
    async def down():
        raise RuntimeError(SECRET)

    monkeypatch.setattr(storage, "service_sightings", down)
    auth._first_run_cache = None

    resp = await client.get(URL)

    assert resp.status_code == 200
    assert resp.json()["data"]["first_run"] is False
    assert SECRET not in resp.text
    assert any(r.levelname == "WARNING" and r.exc_info for r in caplog.records if r.name == auth.logger.name)


async def test_a_stuck_read_is_false_and_doesnt_hold_the_login_page(client: AsyncClient, monkeypatch):
    async def stuck():
        await asyncio.sleep(30)

    monkeypatch.setattr(storage, "service_sightings", stuck)
    monkeypatch.setattr(auth, "FIRST_RUN_READ_SECONDS", 0.01)
    assert await _first_run(client) is False


async def test_a_flood_of_requests_reads_once(client: AsyncClient, install_tenant, monkeypatch):
    reads = 0
    real = storage.service_sightings

    async def counting():
        nonlocal reads
        reads += 1
        return await real()

    monkeypatch.setattr(storage, "service_sightings", counting)
    for _ in range(5):
        assert (await client.get(URL)).json()["data"]["first_run"] is True
    assert reads == 1

    # A burst when the cache has run out shares one read, even before the first answers.
    auth._first_run_cache = (0.0, True)
    answers = await asyncio.gather(*(client.get(URL) for _ in range(20)))
    assert [r.json()["data"]["first_run"] for r in answers] == [True] * 20
    assert reads == 2

    # Past the cache it reads again, and the answer follows.
    await _save_service(install_tenant)
    auth._first_run_cache = (0.0, True)
    assert (await client.get(URL)).json()["data"]["first_run"] is False
    assert reads == 3
