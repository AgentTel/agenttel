"""Regression tests for issue #61 — SLO id format consistency.

Agent-created SLOs use server-side ULIDs (`01K...`). Before this fix,
the manual-create path (`POST /api/slos`) trusted whatever id the client
sent, and the frontend generated UUIDs client-side. Two id formats
coexisted in `slos.id`, breaking lexicographic-by-time sort and any
ULID-aware tooling.

After the fix `POST /api/slos` always assigns a fresh ULID server-side
and ignores the request's `id` field.
"""

from __future__ import annotations

import pytest
from httpx import AsyncClient
from ulid import ULID

pytestmark = pytest.mark.asyncio


def _is_ulid(value: str) -> bool:
    try:
        ULID.from_str(value)
        return True
    except (ValueError, TypeError):
        return False


async def test_create_slo_assigns_ulid_server_side(client: AsyncClient):
    """Posting without an id must still succeed and return a ULID."""
    resp = await client.post(
        "/api/slos",
        json={
            "name": "test-svc-latency-GET /api/foo",
            "service_name": "test-svc",
            "operation_name": "GET /api/foo",
            "slo_type": "latency",
            "target": 100.0,
            "window_days": 30,
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert _is_ulid(data["id"]), f"Expected ULID, got {data['id']!r}"


async def test_create_slo_ignores_client_supplied_id(client: AsyncClient):
    """Even when the client sends a UUID-looking id, the server overrides
    it with a fresh ULID. Closes the historical UUID-vs-ULID split."""
    client_uuid = "c391b614-b642-49c2-a930-130aa9510d17"
    resp = await client.post(
        "/api/slos",
        json={
            "id": client_uuid,
            "name": "test-svc-availability-GET /api/bar",
            "service_name": "test-svc",
            "operation_name": "GET /api/bar",
            "slo_type": "availability",
            "target": 0.999,
            "window_days": 30,
        },
    )
    assert resp.status_code == 200, resp.text
    data = resp.json()["data"]
    assert data["id"] != client_uuid
    assert _is_ulid(data["id"])


async def test_two_manual_creates_have_distinct_ulids(client: AsyncClient):
    """Each create gets its own fresh ULID — guards against accidental
    fixed-string id assignment."""
    payload = {
        "name": "test-svc-latency-GET /api/x",
        "service_name": "test-svc",
        "operation_name": "GET /api/x",
        "slo_type": "latency",
        "target": 100.0,
        "window_days": 30,
    }
    r1 = await client.post("/api/slos", json=payload)
    r2 = await client.post("/api/slos", json={**payload, "operation_name": "GET /api/y"})
    assert r1.status_code == 200 and r2.status_code == 200
    id1 = r1.json()["data"]["id"]
    id2 = r2.json()["data"]["id"]
    assert id1 != id2
    assert _is_ulid(id1) and _is_ulid(id2)
