"""GET /api/onboarding/verify-telemetry: what the first-run screen shows arriving."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient
from ulid import ULID

from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Service
from agenttel_server.models.slo import SloBudget, SloProposal, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.ingest_keys import (
    QUICKSTART_CLIENT_NAME,
    QUICKSTART_KEY_NAME,
    new_ingest_key,
)
from agenttel_server.platform.ingest_stats import ingest_stats
from agenttel_server.platform.telemetry_store import TelemetryStoreUnavailableError, telemetry_store
from tests.sli_traffic import save_slo, write_traffic

URL = "/api/onboarding/verify-telemetry"


async def _verify(client: AsyncClient) -> dict:
    resp = await client.get(URL)
    assert resp.status_code == 200, resp.text
    return resp.json()["data"]


async def _spans_seen() -> dict:
    return {"spans": {"total": 1}, "metrics": {"total": 0}, "logs": {"total": 0}}


async def _key(name: str, client_name: str = "") -> str:
    raw_key, key_hash = new_ingest_key()
    key_id = str(ULID())
    await storage.save_ingest_key(
        key_id=key_id, name=name, key_hash=key_hash, key_prefix=raw_key[:12], client_name=client_name,
        environment="", rate_limit_rpm=10000, created_at=datetime.now(timezone.utc).isoformat(),
        tenant_id=get_tenant_id(),
    )
    return key_id


async def test_a_new_tenant_has_nothing_arriving_yet(client: AsyncClient):
    data = await _verify(client)
    assert data["checklist"]["api_key_created"] is False
    assert data["otlp_endpoint"] == "http://test:4318"
    assert data["first_span_at"] is None and data["first_span_service"] is None
    assert data["last_span_at"] is None
    assert data["spans_per_second"] == 0.0
    assert data["services_sending"] == []
    assert data["services_found"] == 0
    assert data["pending_proposals"] == 0 and data["slo_count"] == 0
    assert data["budgets_warming_until"] is None
    assert data["rejected_recent"] is None  # this tenant's admin isn't the platform admin
    # Kept as they were.
    assert set(data) >= {"checklist", "services_count", "service_names", "ingestion", "all_steps_complete", "tenant_id"}


async def test_budgets_warming_until_is_the_last_budget_to_finish_warming_up(client: AsyncClient):
    early, late = await save_slo(SloType.AVAILABILITY, 0.999), await save_slo(SloType.LATENCY, 300.0)
    soon = datetime.now(timezone.utc) + timedelta(hours=3)
    later = datetime.now(timezone.utc) + timedelta(hours=20)
    for slo, until in ((early, soon), (late, later)):
        await storage.save_slo_budget(SloBudget(
            slo_id=slo.id, budget_remaining=0.9, burn_rate=0.2, warming_up=True, warming_up_until=until,
        ))

    data = await _verify(client)

    assert datetime.fromisoformat(data["budgets_warming_until"].replace("Z", "+00:00")) == later


async def test_the_quickstart_key_and_revoked_keys_do_not_count(client: AsyncClient):
    await _key(QUICKSTART_KEY_NAME, QUICKSTART_CLIENT_NAME)  # seeded for the demo traffic generator
    revoked = await _key("old-app")
    await storage.revoke_ingest_key(revoked)
    assert (await _verify(client))["checklist"]["api_key_created"] is False

    await _key("my-app")
    assert (await _verify(client))["checklist"]["api_key_created"] is True


async def test_the_first_app_key_counts(client: AsyncClient):
    await client.post("/api/onboarding/first-app-key")
    assert (await _verify(client))["checklist"]["api_key_created"] is True


@pytest.fixture(params=["memory", "postgres"])
def store(request):
    """The in-memory store, or the Postgres one every test gets by default."""
    if request.param == "memory":
        return request.getfixturevalue("memory_telemetry_store")
    return telemetry_store


async def test_spans_arriving(client: AsyncClient, store):
    now = datetime.now(timezone.utc)
    first = now - timedelta(hours=2)
    await storage.save_service(Service(name="checkout", first_seen=first, last_seen=now))
    await storage.save_service(Service(name="payments", first_seen=first + timedelta(minutes=3), last_seen=now))
    newest = now - timedelta(seconds=20)
    await write_traffic(store, "checkout", "POST /pay", requests=600, at=now - timedelta(minutes=2))
    await write_traffic(store, "payments", "POST /charge", requests=300, at=newest)
    await write_traffic(store, "inventory", "GET /stock", requests=50, at=now - timedelta(hours=1))

    data = await _verify(client)
    assert datetime.fromisoformat(data["first_span_at"]) == first
    assert data["first_span_service"] == "checkout"
    assert datetime.fromisoformat(data["last_span_at"]) == newest
    assert data["services_sending"] == ["checkout", "payments"]  # inventory is quiet these 5 minutes
    # 900 spans since the start of the minute 5 minutes ago: between 300 and 360 seconds.
    assert 900 / 360 <= data["spans_per_second"] <= 900 / 300
    assert data["services_found"] == data["services_count"] == 2


async def test_last_span_comes_from_the_services_when_nothing_is_recent(client: AsyncClient, memory_telemetry_store):
    now = datetime.now(timezone.utc)
    seen = now - timedelta(minutes=40)
    await storage.save_service(Service(name="checkout", first_seen=now - timedelta(days=1), last_seen=seen))
    await write_traffic(memory_telemetry_store, "checkout", "POST /pay", requests=10, at=seen)

    data = await _verify(client)
    assert datetime.fromisoformat(data["last_span_at"]) == seen
    assert data["spans_per_second"] == 0.0 and data["services_sending"] == []


async def test_an_unavailable_store_leaves_the_rates_unknown(client: AsyncClient, memory_telemetry_store, monkeypatch):
    now = datetime.now(timezone.utc)
    await storage.save_service(Service(name="checkout", first_seen=now - timedelta(days=1), last_seen=now))

    async def down(*args, **kwargs):
        raise TelemetryStoreUnavailableError("clickhouse down")

    monkeypatch.setattr(memory_telemetry_store, "operation_activity", down)
    data = await _verify(client)
    assert data["spans_per_second"] is None and data["services_sending"] is None
    assert data["first_span_service"] == "checkout"  # from Postgres, which still answers
    assert data["last_span_at"] is not None


async def test_proposals_and_slos_are_counted(client: AsyncClient):
    for status in ("pending", "pending", "accepted"):
        await storage.save_slo_proposal(SloProposal(
            id=str(ULID()), agent_id="slo-agent", service_name="checkout", operation_name="POST /pay",
            slo_type=SloType.AVAILABILITY, proposed_target=0.999, reasoning="baseline",
            observed_baseline=0.9995, headroom_pct=10.0, status=status,
        ))
    await save_slo(SloType.AVAILABILITY, 0.999)

    data = await _verify(client)
    assert data["pending_proposals"] == 2
    assert data["slo_count"] == 1
    assert data["checklist"]["slos_proposed"] is True


@pytest.mark.parametrize("header,expected", [
    ({}, "http://test:4318"),
    ({"X-Forwarded-Proto": "https", "X-Forwarded-Host": "agenttel.example.com"}, "https://agenttel.example.com"),
])
async def test_the_endpoint_follows_the_request(client: AsyncClient, header, expected):
    resp = await client.get(URL, headers=header)
    assert resp.json()["data"]["otlp_endpoint"] == expected


async def test_a_local_install_names_the_network_for_containers(client: AsyncClient, monkeypatch):
    monkeypatch.setattr(settings, "otlp_network", "agenttel-otlp")
    local = await client.get(URL, headers={"Host": "localhost:3000"})
    assert local.json()["data"]["otlp_network"] == "agenttel-otlp"
    proxied = await client.get(URL, headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "agenttel.example.com"})
    assert proxied.json()["data"]["otlp_network"] is None


# --- a failed read is never an empty install ----------------------------------------------------

SECRET = "connection to 10.0.0.5 refused: password=hunter2"


def _fail(monkeypatch, *names: str) -> None:
    async def down(*args, **kwargs):
        raise RuntimeError(SECRET)

    for name in names:
        monkeypatch.setattr(storage, name, down)


def _warned_with_the_exception(caplog) -> bool:
    return any(
        r.levelname == "WARNING" and r.name == "agenttel_server.api.onboarding" and r.exc_info
        and SECRET in str(r.exc_info[1])
        for r in caplog.records
    )


async def test_a_healthy_check_has_nothing_unreadable(client: AsyncClient):
    assert (await _verify(client))["unreadable"] == []


@pytest.mark.parametrize("read", ["list_services", "count_services", "service_sightings"])
async def test_unreadable_services_are_a_503_not_a_fresh_install(client: AsyncClient, monkeypatch, caplog, read):
    _fail(monkeypatch, read)

    resp = await client.get(URL)

    assert resp.status_code == 503
    body = resp.json()
    assert set(body) == {"data", "error", "detail"}
    assert body["data"] is None
    assert body["error"]["code"] == "telemetry_check_unavailable"
    assert set(body["error"]) == {"code", "message"}
    assert body["detail"] == body["error"]["message"]
    assert SECRET not in resp.text and "RuntimeError" not in resp.text
    assert _warned_with_the_exception(caplog)


async def test_unreadable_keys_are_null_and_named(client: AsyncClient, monkeypatch, caplog):
    await save_slo(SloType.AVAILABILITY, 0.999)
    _fail(monkeypatch, "list_ingest_keys")

    resp = await client.get(URL)

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["checklist"]["api_key_created"] is None
    assert data["unreadable"] == ["keys"]
    # What was read still answers.
    assert data["slo_count"] == 1 and data["pending_proposals"] == 0 and data["checklist"]["slos_proposed"] is False
    assert SECRET not in resp.text
    assert _warned_with_the_exception(caplog)


@pytest.mark.parametrize("read", ["count_slo_proposals", "count_slos", "get_all_slo_budgets"])
async def test_unreadable_slos_are_null_and_named(client: AsyncClient, monkeypatch, caplog, read):
    await client.post("/api/onboarding/first-app-key")
    _fail(monkeypatch, read)

    resp = await client.get(URL)

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["checklist"]["slos_proposed"] is None
    assert data["pending_proposals"] is None and data["slo_count"] is None
    assert data["budgets_warming_until"] is None
    assert data["unreadable"] == ["slos"]
    # What was read still answers.
    assert data["checklist"]["api_key_created"] is True
    assert SECRET not in resp.text
    assert _warned_with_the_exception(caplog)


async def test_both_unreadable_are_both_named(client: AsyncClient, monkeypatch):
    _fail(monkeypatch, "list_ingest_keys", "count_slos")
    data = await _verify(client)
    assert data["unreadable"] == ["keys", "slos"]
    assert data["checklist"]["api_key_created"] is None and data["slo_count"] is None


async def test_an_unfinished_step_that_was_read_settles_complete(client: AsyncClient, monkeypatch):
    _fail(monkeypatch, "list_ingest_keys")  # and there are no services yet
    assert (await _verify(client))["all_steps_complete"] is False


async def test_complete_is_unknown_when_only_an_unread_step_could_be_unfinished(client: AsyncClient, monkeypatch):
    now = datetime.now(timezone.utc)
    await storage.save_service(Service(name="checkout", first_seen=now, last_seen=now))
    await save_slo(SloType.AVAILABILITY, 0.999)
    await _key("my-app")
    monkeypatch.setattr(ingest_stats, "get_stats", _spans_seen)
    assert (await _verify(client))["all_steps_complete"] is True

    _fail(monkeypatch, "list_ingest_keys")
    assert (await _verify(client))["all_steps_complete"] is None
