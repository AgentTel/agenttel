"""Chat with no telemetry yet: how to send some."""

from __future__ import annotations

from httpx import AsyncClient


async def test_with_no_data_it_points_at_real_ingest_not_the_demo_endpoints_or_a_laptops_address(client: AsyncClient):
    """The demo endpoints are off by default, so "POST /api/demo/seed" was a dead end; and localhost:4318 is
    wrong anywhere off the laptop, so the reply names where Settings shows the endpoint and the key."""
    resp = await client.post("/api/chat", json={"message": "how are my services doing?"})

    assert resp.status_code == 200, resp.text
    assert resp.json()["data"]["reply"] == (
        "No telemetry yet. To get started:\n"
        "1. Point an OpenTelemetry exporter at the ingest service with your ingest key; Settings → Connect your app "
        "has both. Or run the demo traffic: `docker compose --profile demo up -d`\n"
        "2. Wait a minute for services to appear, then ask me again."
    )
