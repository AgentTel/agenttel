"""Tests for WebSocket event bus and endpoint."""

from __future__ import annotations

import asyncio
import json

import pytest
from starlette.testclient import TestClient

from agenttel_server.main import app
from agenttel_server.ws.events import EventBus, event_bus

# ---------------------------------------------------------------------------
# 1. EventBus publish/subscribe (unit test — no WebSocket transport needed)
# ---------------------------------------------------------------------------


class FakeWebSocket:
    """Minimal stand-in that records sent messages."""

    def __init__(self) -> None:
        self.messages: list[str] = []

    async def send_text(self, data: str) -> None:
        self.messages.append(data)


@pytest.fixture
def fresh_bus() -> EventBus:
    """Return an isolated EventBus for each test."""
    return EventBus()


async def test_publish_delivers_to_subscribers(
    fresh_bus: EventBus, isolated_test_tenant: str,
) -> None:
    # EventBus.publish reads tenant_id from ContextVar (per-test tenant) and
    # filters subscribers by the tenant they connected with — so register
    # the fakes under the per-test tenant so they match the publish.
    ws1 = FakeWebSocket()
    ws2 = FakeWebSocket()
    fresh_bus.connect(ws1, tenant_id=isolated_test_tenant)  # type: ignore[arg-type]
    fresh_bus.connect(ws2, tenant_id=isolated_test_tenant)  # type: ignore[arg-type]

    await fresh_bus.publish("slo_proposed", {"target": 0.999}, agent_id="slo-agent")

    assert len(ws1.messages) == 1
    assert len(ws2.messages) == 1

    parsed = json.loads(ws1.messages[0])
    assert parsed["type"] == "slo_proposed"
    assert parsed["agent_id"] == "slo-agent"
    assert parsed["data"]["target"] == 0.999
    assert "timestamp" in parsed


async def test_publish_removes_stale_clients(
    fresh_bus: EventBus, isolated_test_tenant: str,
) -> None:
    """If a client raises on send_text, it should be removed."""

    class BrokenWS:
        async def send_text(self, data: str) -> None:
            raise ConnectionError("gone")

    good = FakeWebSocket()
    bad = BrokenWS()
    fresh_bus.connect(good, tenant_id=isolated_test_tenant)  # type: ignore[arg-type]
    fresh_bus.connect(bad, tenant_id=isolated_test_tenant)  # type: ignore[arg-type]
    assert fresh_bus.client_count == 2

    await fresh_bus.publish("test", {"x": 1})

    assert fresh_bus.client_count == 1
    assert len(good.messages) == 1


async def test_publish_no_clients_is_noop(fresh_bus: EventBus) -> None:
    """Publishing with zero clients should not raise."""
    await fresh_bus.publish("test", {"x": 1})  # should not raise


# ---------------------------------------------------------------------------
# 2 & 3. WebSocket connection and event broadcasting via ASGI test client
# ---------------------------------------------------------------------------


def test_websocket_connect_and_receive() -> None:
    """Connect to /ws/events and verify we can receive a broadcast."""
    client = TestClient(app)

    with client.websocket_connect("/ws/events") as ws:
        # The endpoint registers the connection under tenant="default" when
        # auth is disabled. Publish with broadcast=True to bypass the tenant
        # filter (the per-test tenant ContextVar would otherwise filter this
        # connection out).
        loop = asyncio.new_event_loop()
        loop.run_until_complete(
            event_bus.publish(
                "incident_created",
                {"id": "inc-1", "severity": "high"},
                broadcast=True,
            )
        )
        loop.close()

        data = ws.receive_json()
        assert data["type"] == "incident_created"
        assert data["data"]["id"] == "inc-1"
        assert data["data"]["severity"] == "high"
        assert "timestamp" in data


def test_websocket_disconnect_cleans_up() -> None:
    """After disconnecting, the client should be removed from EventBus."""
    client = TestClient(app)
    before = event_bus.client_count

    with client.websocket_connect("/ws/events"):
        assert event_bus.client_count == before + 1

    # After context exits, the client should be removed
    assert event_bus.client_count == before
