"""Ingest API key authentication tests."""

from __future__ import annotations

from unittest.mock import patch

import pytest
from httpx import AsyncClient
from prometheus_client import REGISTRY

from agenttel_server.data.storage import storage
from agenttel_server.middleware import ingest_auth


async def _create_key(client: AsyncClient, name: str = "test-key") -> dict:
    """Helper: create an ingest key and return the response data."""
    resp = await client.post(
        "/api/data-sources/keys",
        json={"name": name, "client_name": "TestClient", "environment": "test"},
    )
    assert resp.status_code == 200
    return resp.json()["data"]


async def test_create_and_list_ingest_key(client: AsyncClient):
    data = await _create_key(client, "my-key")
    assert "raw_key" in data
    assert data["raw_key"].startswith("at_")
    assert data["key"]["name"] == "my-key"

    # List and verify
    resp = await client.get("/api/data-sources")
    assert resp.status_code == 200
    keys = resp.json()["data"]
    assert any(k["name"] == "my-key" for k in keys)


async def test_revoke_ingest_key(client: AsyncClient):
    data = await _create_key(client, "revoke-me")
    key_id = data["key"]["id"]

    resp = await client.delete(f"/api/data-sources/keys/{key_id}")
    assert resp.status_code == 200
    assert resp.json()["data"]["revoked"] is True

    # Verify it's revoked in the list
    resp = await client.get("/api/data-sources")
    keys = resp.json()["data"]
    revoked_key = next(k for k in keys if k["id"] == key_id)
    assert revoked_key["revoked_at"] is not None


async def test_ingest_metrics_no_key_auth_disabled(client: AsyncClient):
    """Without key when auth disabled → succeeds (header optional)."""
    resp = await client.post(
        "/v1/metrics",
        json={"resourceMetrics": []},
    )
    assert resp.status_code == 200


async def test_ingest_logs_no_key_auth_disabled(client: AsyncClient):
    """Without key when auth disabled → succeeds (header optional)."""
    resp = await client.post(
        "/v1/logs",
        json={"resourceLogs": []},
    )
    assert resp.status_code == 200


async def test_ingest_metrics_with_valid_key(client: AsyncClient):
    data = await _create_key(client)
    raw_key = data["raw_key"]

    resp = await client.post(
        "/v1/metrics",
        json={"resourceMetrics": []},
        headers={"X-AgentTel-API-Key": raw_key},
    )
    assert resp.status_code == 200
    assert resp.json()["data"]["processed"] == 0


async def test_ingest_logs_with_valid_key(client: AsyncClient):
    data = await _create_key(client)
    raw_key = data["raw_key"]

    resp = await client.post(
        "/v1/logs",
        json={"resourceLogs": []},
        headers={"X-AgentTel-API-Key": raw_key},
    )
    assert resp.status_code == 200
    assert resp.json()["data"]["processed"] == 0


async def test_revoked_key_rejected(client: AsyncClient):
    """Revoked keys are rejected when auth is enabled."""
    data = await _create_key(client, "soon-revoked")
    raw_key = data["raw_key"]
    key_id = data["key"]["id"]

    with patch("agenttel_server.middleware.ingest_auth.settings") as mock_settings:
        mock_settings.auth_enabled = True

        # Key works before revocation
        resp = await client.post(
            "/v1/metrics",
            json={"resourceMetrics": []},
            headers={"X-AgentTel-API-Key": raw_key},
        )
        assert resp.status_code == 200

        # Revoke
        await client.delete(f"/api/data-sources/keys/{key_id}")

        # Key rejected after revocation
        resp = await client.post(
            "/v1/metrics",
            json={"resourceMetrics": []},
            headers={"X-AgentTel-API-Key": raw_key},
        )
        assert resp.status_code == 401


async def test_invalid_key_rejected(client: AsyncClient):
    """Invalid keys are rejected when auth is enabled."""
    with patch("agenttel_server.middleware.ingest_auth.settings") as mock_settings:
        mock_settings.auth_enabled = True

        resp = await client.post(
            "/v1/metrics",
            json={"resourceMetrics": []},
            headers={"X-AgentTel-API-Key": "at_fake_invalid_12345"},
        )
        assert resp.status_code == 401


# --- key cache, lookup failures and 429 ---------------------------------------


@pytest.fixture
def auth_on():
    """Ingest keys required; the rest of the app keeps auth off (as the tests above)."""
    with patch("agenttel_server.middleware.ingest_auth.settings") as mock_settings:
        mock_settings.auth_enabled = True
        yield


@pytest.fixture
def lookups(monkeypatch):
    """Counts Postgres key lookups."""
    calls: list[str] = []
    real = storage.get_ingest_key_by_hash

    async def counting(key_hash: str):
        calls.append(key_hash)
        return await real(key_hash)

    monkeypatch.setattr(storage, "get_ingest_key_by_hash", counting)
    return calls


async def _post(client: AsyncClient, key: str):
    return await client.post("/v1/metrics", json={"resourceMetrics": []}, headers={"X-AgentTel-API-Key": key})


async def test_a_known_key_is_looked_up_once_per_ttl(client: AsyncClient, auth_on, lookups):
    raw_key = (await _create_key(client))["raw_key"]
    for _ in range(3):
        assert (await _post(client, raw_key)).status_code == 200
    assert len(lookups) == 1


async def test_key_checks_are_counted_by_result(client: AsyncClient, auth_on):
    def counted(result: str) -> float:
        return REGISTRY.get_sample_value("agenttel_ingest_key_lookups_total", {"result": result}) or 0.0

    raw_key = (await _create_key(client))["raw_key"]
    database, cached = counted("database"), counted("cached")
    for _ in range(3):
        assert (await _post(client, raw_key)).status_code == 200
    assert (counted("database"), counted("cached")) == (database + 1, cached + 2)


async def test_an_unknown_key_is_cached_briefly(client: AsyncClient, auth_on, lookups, monkeypatch):
    for _ in range(3):
        assert (await _post(client, "at_nobody")).status_code == 401
    assert len(lookups) == 1

    monkeypatch.setattr(ingest_auth, "UNKNOWN_KEY_CACHE_TTL_SEC", 0.0)
    ingest_auth.ingest_key_cache.clear()
    await _post(client, "at_nobody")
    await _post(client, "at_nobody")
    assert len(lookups) == 3  # expired at once: every request looks up again


async def test_a_key_revoked_elsewhere_works_until_the_cache_expires(client: AsyncClient, auth_on):
    data = await _create_key(client)
    assert (await _post(client, data["raw_key"])).status_code == 200

    await storage.revoke_ingest_key(data["key"]["id"])  # another process revoked it
    assert (await _post(client, data["raw_key"])).status_code == 200  # cached for up to 60 s

    ingest_auth.ingest_key_cache.clear()  # the TTL ran out
    assert (await _post(client, data["raw_key"])).status_code == 401


async def test_a_failed_lookup_is_503_and_not_cached(client: AsyncClient, auth_on, monkeypatch):
    raw_key = (await _create_key(client))["raw_key"]

    async def down(key_hash: str):
        raise ConnectionError("postgres down")

    with monkeypatch.context() as outage:  # Postgres is back when the block ends
        outage.setattr(storage, "get_ingest_key_by_hash", down)
        resp = await _post(client, raw_key)
    assert resp.status_code == 503  # retryable: a 401 would make the exporter drop the data
    assert "Ingest key lookup unavailable; try again shortly" in resp.text  # not the telemetry store's sentence
    assert resp.headers["Retry-After"] == ingest_auth.STORE_RETRY_AFTER_SEC

    assert (await _post(client, raw_key)).status_code == 200


async def test_over_the_key_rate_limit_is_429_with_retry_after(client: AsyncClient, auth_on, monkeypatch):
    raw_key = (await _create_key(client))["raw_key"]
    monkeypatch.setattr(ingest_auth, "_check_key_rate_limit", lambda key_id, limit: False)
    resp = await _post(client, raw_key)
    assert resp.status_code == 429
    assert resp.headers["Retry-After"] == "1"  # 10,000 rpm refills a token every 6 ms


def test_the_cache_is_bounded(monkeypatch):
    monkeypatch.setattr(ingest_auth, "KEY_CACHE_SIZE", 2)
    cache = ingest_auth.IngestKeyCache()
    for key in ("a", "b", "c"):
        cache.put(key, {"id": key})
    assert cache.get("a") is ingest_auth._MISS
    assert cache.get("c") == {"id": "c"}


def test_unknown_keys_never_evict_known_ones(monkeypatch):
    monkeypatch.setattr(ingest_auth, "KEY_CACHE_SIZE", 2)
    cache = ingest_auth.IngestKeyCache()
    cache.put("real", {"id": "real"})
    for i in range(10):  # a flood of random keys
        cache.put(f"random-{i}", None)
    assert cache.get("real") == {"id": "real"}
    assert cache.get("random-9") is None and cache.get("random-0") is ingest_auth._MISS


async def test_a_flood_of_unknown_keys_stops_reaching_postgres(client: AsyncClient, auth_on, lookups, monkeypatch):
    monkeypatch.setattr(ingest_auth, "FAILED_LOOKUPS_PER_MINUTE", 3)
    real_key = (await _create_key(client))["raw_key"]
    assert (await _post(client, real_key)).status_code == 200  # cached from here on

    codes = [(await _post(client, f"at_random_{i}")).status_code for i in range(6)]
    assert codes == [401, 401, 401, 429, 429, 429]
    assert len(lookups) == 1 + 3  # the real key once, then three failed lookups; the rest cost nothing
    blocked = await _post(client, "at_random_again")
    assert 1 <= int(blocked.headers["Retry-After"]) <= 60

    assert (await _post(client, real_key)).status_code == 200  # a cached, valid key from the same IP still works
    assert (await _post(client, "at_random_0")).status_code == 401  # a cached unknown key costs nothing either


def test_the_failure_window_resets_after_a_minute(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(ingest_auth.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(ingest_auth, "FAILED_LOOKUPS_PER_MINUTE", 2)
    limiter = ingest_auth.FailedLookupLimiter()
    limiter.record("10.0.0.1")
    limiter.record("10.0.0.1")
    assert limiter.retry_after("10.0.0.1") == 60
    assert limiter.retry_after("10.0.0.2") is None  # per IP
    clock[0] += 45
    assert limiter.retry_after("10.0.0.1") == 15
    clock[0] += 15
    assert limiter.retry_after("10.0.0.1") is None


async def test_a_known_key_keeps_working_through_a_flood_after_its_ttl(client: AsyncClient, auth_on, monkeypatch):
    """Behind a proxy the flood and the real exporter share an IP."""
    monkeypatch.setattr(ingest_auth, "FAILED_LOOKUPS_PER_MINUTE", 2)
    real_key = (await _create_key(client))["raw_key"]
    assert (await _post(client, real_key)).status_code == 200
    for i in range(3):
        await _post(client, f"at_flood_{i}")
    entries = ingest_auth.ingest_key_cache._known.entries
    for entry_key, (_, row) in list(entries.items()):
        entries[entry_key] = (0.0, row)  # its cache entry has expired
    assert (await _post(client, real_key)).status_code == 200
    assert (await _post(client, "at_new_unknown")).status_code == 429


async def test_a_rotated_key_works_until_its_grace_period_ends(client: AsyncClient, auth_on):
    data = await _create_key(client, "rotated")
    old_raw = data["raw_key"]

    rotated = (await client.post(f"/api/data-sources/{data['key']['id']}/rotate")).json()["data"]
    assert (await _post(client, rotated["raw_key"])).status_code == 200
    assert (await _post(client, old_raw)).status_code == 200  # still inside the grace period

    await storage.revoke_ingest_key(data["key"]["id"])  # the grace period is cut short
    ingest_auth.ingest_key_cache.clear()
    assert (await _post(client, old_raw)).status_code == 401


def test_key_is_revoked_reads_revoked_at_as_a_time():
    from datetime import datetime, timedelta, timezone

    from agenttel_server.platform.ingest_keys import key_is_revoked

    now = datetime(2026, 10, 26, 12, 0, tzinfo=timezone.utc)
    assert not key_is_revoked({"revoked_at": None}, now)
    assert key_is_revoked({"revoked_at": (now - timedelta(seconds=1)).isoformat()}, now)
    assert not key_is_revoked({"revoked_at": (now + timedelta(hours=24)).isoformat()}, now)
    assert key_is_revoked({"revoked_at": "garbage"}, now)  # unreadable: fail closed


# --- failed lookups count each client behind a trusted proxy -----------------


async def _post_from(client: AsyncClient, key: str, forwarded_for: str):
    return await client.post(
        "/v1/metrics", json={"resourceMetrics": []},
        headers={"X-AgentTel-API-Key": key, "X-Forwarded-For": forwarded_for},
    )


async def test_behind_a_trusted_proxy_one_client_s_flood_throttles_only_that_client(
    client: AsyncClient, auth_on, monkeypatch,
):
    """Behind the bundled nginx every exporter reached ingest from nginx's address, so one sender of bad keys
    throttled new keys for everyone. Through a proxy in TRUSTED_PROXIES, each client has its own count."""
    from agenttel_server.config import settings

    monkeypatch.setattr(settings, "trusted_proxies", "127.0.0.1")  # the test client's own address
    monkeypatch.setattr(ingest_auth, "FAILED_LOOKUPS_PER_MINUTE", 2)
    codes = [(await _post_from(client, f"at_flood_{i}", "203.0.113.9")).status_code for i in range(3)]
    assert codes == [401, 401, 429]

    # Another client behind the same proxy, with a key this process has never seen, still reaches Postgres
    new_key = (await _create_key(client, "new-exporter"))["raw_key"]
    assert (await _post_from(client, new_key, "198.51.100.4")).status_code == 200
    assert (await _post_from(client, "at_another_unknown", "198.51.100.4")).status_code == 401


async def test_the_header_from_a_peer_not_trusted_is_never_read(client: AsyncClient, auth_on, monkeypatch):
    """Without TRUSTED_PROXIES, a client can't dodge its own count by writing a new X-Forwarded-For each time."""
    from agenttel_server.config import settings

    monkeypatch.setattr(settings, "trusted_proxies", "")
    monkeypatch.setattr(ingest_auth, "FAILED_LOOKUPS_PER_MINUTE", 2)
    codes = [(await _post_from(client, f"at_dodge_{i}", f"203.0.113.{i}")).status_code for i in range(3)]
    assert codes == [401, 401, 429]
