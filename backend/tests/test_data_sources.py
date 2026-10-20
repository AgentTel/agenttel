"""Data Sources API tests — ingest key CRUD."""

from __future__ import annotations

from httpx import AsyncClient


async def test_create_key(client: AsyncClient):
    resp = await client.post(
        "/api/data-sources/keys",
        json={
            "name": "prod-key",
            "client_name": "MyApp",
            "environment": "production",
            "rate_limit_rpm": 5000,
        },
    )

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["raw_key"].startswith("at_")
    assert data["key"]["name"] == "prod-key"
    assert data["key"]["client_name"] == "MyApp"
    assert data["key"]["environment"] == "production"
    assert data["key"]["rate_limit_rpm"] == 5000


async def test_list_keys(client: AsyncClient):
    # Create a key first
    await client.post(
        "/api/data-sources/keys",
        json={"name": "list-test-key"},
    )

    resp = await client.get("/api/data-sources")
    assert resp.status_code == 200
    keys = resp.json()["data"]
    assert len(keys) >= 1
    assert any(k["name"] == "list-test-key" for k in keys)


async def test_revoke_key(client: AsyncClient):
    create_resp = await client.post(
        "/api/data-sources/keys",
        json={"name": "revoke-test"},
    )
    key_id = create_resp.json()["data"]["key"]["id"]

    # Revoke
    resp = await client.delete(f"/api/data-sources/keys/{key_id}")
    assert resp.status_code == 200
    assert resp.json()["data"]["revoked"] is True

    # Verify in list
    list_resp = await client.get("/api/data-sources")
    key = next(k for k in list_resp.json()["data"] if k["id"] == key_id)
    assert key["revoked_at"] is not None


async def test_revoke_nonexistent_key(client: AsyncClient):
    resp = await client.delete("/api/data-sources/keys/nonexistent-id")
    assert resp.status_code == 404


async def test_create_key_duplicate_name(client: AsyncClient):
    """Duplicate names are allowed -- each key gets a unique ID."""
    resp1 = await client.post(
        "/api/data-sources/keys",
        json={"name": "same-name"},
    )
    resp2 = await client.post(
        "/api/data-sources/keys",
        json={"name": "same-name"},
    )

    assert resp1.status_code == 200
    assert resp2.status_code == 200
    assert resp1.json()["data"]["key"]["id"] != resp2.json()["data"]["key"]["id"]


async def test_create_key_default_values(client: AsyncClient):
    """Keys created with minimal params get default values."""
    resp = await client.post(
        "/api/data-sources/keys",
        json={"name": "minimal"},
    )

    assert resp.status_code == 200
    key = resp.json()["data"]["key"]
    assert key["client_name"] == ""
    assert key["environment"] == ""
    assert key["rate_limit_rpm"] == 10000


async def test_per_key_ingest_usage_says_it_is_not_tracked(client):
    """It used to raise (no such storage method) and the UI showed made-up numbers (#142)."""
    for path in ("/api/data-sources/keys/k1/usage", "/api/data-sources/k1/usage"):
        resp = await client.get(path)
        assert resp.status_code == 501
        assert "isn't tracked" in resp.json()["detail"]
