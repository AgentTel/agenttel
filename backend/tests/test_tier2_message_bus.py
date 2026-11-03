"""Tier 2 integration tests — Message Bus (pub/sub and point-to-point messaging).

Tests cover:
  - InMemoryBus via the create_bus() factory
  - Pub/sub topic-based delivery, multi-subscriber fan-out, topic isolation
  - Point-to-point send/response and error handling
  - AgentCoordinator pub/sub (EventType-based), handler registration, cross-agent messaging
  - Resilience: rapid publishing, concurrent subscribe/publish
"""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from agenttel_server.agents.coordinator import (
    AgentCoordinator,
    AgentMessage,
)
from agenttel_server.models.events import AgentEvent, EventType
from agenttel_server.platform.bus import InMemoryBus, create_bus
from agenttel_server.platform.bus.base import BusMessage

pytestmark = pytest.mark.asyncio


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def bus() -> InMemoryBus:
    """Return a fresh InMemoryBus for each test."""
    return InMemoryBus()


@pytest.fixture
def coord() -> AgentCoordinator:
    """Return a fresh AgentCoordinator (not the global singleton) for isolation."""
    return AgentCoordinator()


# ===========================================================================
# Bus Core Tests
# ===========================================================================


class TestBusFactory:
    """Tests for the create_bus() factory."""

    async def test_create_bus_returns_inmemory_without_redis(self):
        """Factory returns InMemoryBus when Redis is not available."""
        b = create_bus()
        assert isinstance(b, InMemoryBus)


class TestBusPubSub:
    """Pub/sub tests for InMemoryBus."""

    async def test_publish_subscribe_single_topic(self, bus: InMemoryBus):
        """Subscribe to a topic, publish an event, verify delivery."""
        received: list[BusMessage] = []

        async def handler(msg: BusMessage) -> dict:
            received.append(msg)
            return {}

        bus.subscribe("alerts", handler)
        await bus.publish("alerts", {"severity": "critical"}, sender="watcher-agent")

        assert len(received) == 1
        assert received[0].topic == "alerts"
        assert received[0].payload == {"severity": "critical"}
        assert received[0].from_agent == "watcher-agent"
        assert received[0].to_agent == "*"

    async def test_publish_subscribe_multiple_subscribers(self, bus: InMemoryBus):
        """Three subscribers on same topic all receive the event."""
        received_a: list[BusMessage] = []
        received_b: list[BusMessage] = []
        received_c: list[BusMessage] = []

        async def handler_a(msg: BusMessage) -> dict:
            received_a.append(msg)
            return {}

        async def handler_b(msg: BusMessage) -> dict:
            received_b.append(msg)
            return {}

        async def handler_c(msg: BusMessage) -> dict:
            received_c.append(msg)
            return {}

        bus.subscribe("incidents", handler_a)
        bus.subscribe("incidents", handler_b)
        bus.subscribe("incidents", handler_c)

        await bus.publish("incidents", {"id": "INC-001"}, sender="responder-agent")

        assert len(received_a) == 1
        assert len(received_b) == 1
        assert len(received_c) == 1
        # All three received the same payload
        for received in (received_a, received_b, received_c):
            assert received[0].payload == {"id": "INC-001"}

    async def test_publish_subscribe_different_topics(self, bus: InMemoryBus):
        """Subscribers on different topics only receive their own events."""
        alerts: list[BusMessage] = []
        incidents: list[BusMessage] = []

        async def alert_handler(msg: BusMessage) -> dict:
            alerts.append(msg)
            return {}

        async def incident_handler(msg: BusMessage) -> dict:
            incidents.append(msg)
            return {}

        bus.subscribe("alerts", alert_handler)
        bus.subscribe("incidents", incident_handler)

        await bus.publish("alerts", {"type": "alert"}, sender="monitor")
        await bus.publish("incidents", {"type": "incident"}, sender="responder-agent")

        assert len(alerts) == 1
        assert alerts[0].payload == {"type": "alert"}
        assert len(incidents) == 1
        assert incidents[0].payload == {"type": "incident"}

    async def test_unsubscribe_stops_delivery_via_list_removal(self, bus: InMemoryBus):
        """After removing a handler from the subscriber list, it stops receiving."""
        received: list[BusMessage] = []

        async def handler(msg: BusMessage) -> dict:
            received.append(msg)
            return {}

        bus.subscribe("events", handler)
        await bus.publish("events", {"seq": 1})

        assert len(received) == 1

        # InMemoryBus uses a list, so remove the handler directly
        bus._subscribers["events"].remove(handler)
        await bus.publish("events", {"seq": 2})

        # Should still be 1 — second event not delivered
        assert len(received) == 1

    async def test_publish_no_subscribers(self, bus: InMemoryBus):
        """Publishing to a topic with no subscribers does not crash."""
        # Should complete without error
        await bus.publish("nonexistent-topic", {"data": "test"}, sender="agent-x")

        # Message still recorded in log
        recent = bus.recent_messages()
        assert len(recent) == 1
        assert recent[0].topic == "nonexistent-topic"

    async def test_subscriber_exception_does_not_block_others(self, bus: InMemoryBus):
        """If one subscriber raises, others still receive the event."""
        received: list[BusMessage] = []

        async def bad_handler(msg: BusMessage) -> dict:
            raise RuntimeError("handler exploded")

        async def good_handler(msg: BusMessage) -> dict:
            received.append(msg)
            return {}

        bus.subscribe("topic", bad_handler)
        bus.subscribe("topic", good_handler)

        await bus.publish("topic", {"key": "value"})

        # good_handler still received despite bad_handler raising
        assert len(received) == 1
        assert received[0].payload == {"key": "value"}


# ===========================================================================
# Point-to-Point Tests
# ===========================================================================


class TestBusPointToPoint:
    """Point-to-point (send/response) tests for InMemoryBus."""

    async def test_send_message_to_handler(self, bus: InMemoryBus):
        """Register a handler, send a message, verify handler called."""
        calls: list[BusMessage] = []

        async def handler(msg: BusMessage) -> dict:
            calls.append(msg)
            return {"status": "processed"}

        bus.register_handler("slo-agent", handler)

        msg = BusMessage(
            from_agent="responder-agent",
            to_agent="slo-agent",
            topic="query",
            payload={"service": "payment-service"},
        )
        response = await bus.send(msg)

        assert len(calls) == 1
        assert calls[0].from_agent == "responder-agent"
        assert response.from_agent == "slo-agent"
        assert response.data == {"status": "processed"}
        assert response.error is None

    async def test_send_message_no_handler(self, bus: InMemoryBus):
        """Sending to an unregistered agent returns an error, no crash."""
        msg = BusMessage(
            from_agent="watcher-agent",
            to_agent="missing-agent",
            topic="query",
            payload={},
        )
        response = await bus.send(msg)

        assert response.error is not None
        assert "missing-agent" in response.error
        assert response.from_agent == "missing-agent"

    async def test_send_message_response(self, bus: InMemoryBus):
        """Handler returns data that the sender receives in the response."""
        async def handler(msg: BusMessage) -> dict:
            return {"budget_remaining": 0.42, "service": msg.payload.get("service")}

        bus.register_handler("error-budget-agent", handler)

        msg = BusMessage(
            from_agent="other-agent",
            to_agent="error-budget-agent",
            topic="budget-query",
            payload={"service": "checkout-svc"},
        )
        response = await bus.send(msg)

        assert response.error is None
        assert response.data["budget_remaining"] == 0.42
        assert response.data["service"] == "checkout-svc"

    async def test_send_handler_exception_returns_error(self, bus: InMemoryBus):
        """If the handler raises, the response contains the error string."""
        async def broken_handler(msg: BusMessage) -> dict:
            raise ValueError("database connection lost")

        bus.register_handler("broken-agent", broken_handler)

        msg = BusMessage(
            from_agent="caller",
            to_agent="broken-agent",
            topic="query",
            payload={},
        )
        response = await bus.send(msg)

        assert response.error is not None
        assert "database connection lost" in response.error
        assert response.from_agent == "broken-agent"

    async def test_recent_messages_records_send(self, bus: InMemoryBus):
        """Sent messages appear in recent_messages()."""
        async def handler(msg: BusMessage) -> dict:
            return {}

        bus.register_handler("target", handler)

        msg = BusMessage(
            from_agent="sender",
            to_agent="target",
            topic="ping",
            payload={"seq": 1},
        )
        await bus.send(msg)

        recent = bus.recent_messages()
        assert len(recent) == 1
        assert recent[0].from_agent == "sender"
        assert recent[0].to_agent == "target"


# ===========================================================================
# Coordinator Integration Tests
# ===========================================================================


class TestCoordinatorPubSub:
    """Tests for AgentCoordinator pub/sub (EventType-based)."""

    async def test_coordinator_publish_event(self, coord: AgentCoordinator):
        """Coordinator publishes event, subscriber receives AgentEvent."""
        received: list[AgentEvent] = []

        async def handler(event: AgentEvent) -> None:
            received.append(event)

        coord.subscribe("responder-agent", EventType.ALERT_FIRED, handler)

        event = AgentEvent(
            event_type=EventType.ALERT_FIRED,
            source_agent="watcher-agent",
            data={"service": "api-gateway", "metric": "error_rate", "value": 0.15},
        )
        notified = await coord.publish_event(event)

        assert notified == 1
        assert len(received) == 1
        assert received[0].event_type == EventType.ALERT_FIRED
        assert received[0].source_agent == "watcher-agent"
        assert received[0].data["service"] == "api-gateway"

    async def test_coordinator_subscribe_event_type(self, coord: AgentCoordinator):
        """Subscribe to specific EventType, only receive matching events."""
        incident_events: list[AgentEvent] = []
        budget_events: list[AgentEvent] = []

        async def incident_handler(event: AgentEvent) -> None:
            incident_events.append(event)

        async def budget_handler(event: AgentEvent) -> None:
            budget_events.append(event)

        coord.subscribe("responder-agent", EventType.INCIDENT_CREATED, incident_handler)
        coord.subscribe("error-budget-agent", EventType.BUDGET_ZONE_CHANGED, budget_handler)

        # Publish incident event
        await coord.publish_event(AgentEvent(
            event_type=EventType.INCIDENT_CREATED,
            source_agent="responder-agent",
            data={"incident_id": "INC-042"},
        ))

        # Publish budget event
        await coord.publish_event(AgentEvent(
            event_type=EventType.BUDGET_ZONE_CHANGED,
            source_agent="error-budget-agent",
            data={"zone": "warning"},
        ))

        assert len(incident_events) == 1
        assert incident_events[0].data["incident_id"] == "INC-042"
        assert len(budget_events) == 1
        assert budget_events[0].data["zone"] == "warning"

    async def test_coordinator_publish_no_subscribers(self, coord: AgentCoordinator):
        """Publishing with no subscribers returns 0 and does not crash."""
        event = AgentEvent(
            event_type=EventType.DEPLOY_DETECTED,
            source_agent="tracer-agent",
            data={"version": "v2.1.0"},
        )
        notified = await coord.publish_event(event)

        assert notified == 0
        # Event still recorded in log
        assert len(coord.recent_events()) == 1

    async def test_coordinator_multiple_subscribers_same_event(self, coord: AgentCoordinator):
        """Multiple agents subscribing to the same EventType all get notified."""
        received_by: dict[str, list[AgentEvent]] = {
            "error-budget-agent": [],
            "other-agent": [],
        }

        async def eb_handler(event: AgentEvent) -> None:
            received_by["error-budget-agent"].append(event)

        async def other_handler(event: AgentEvent) -> None:
            received_by["other-agent"].append(event)

        coord.subscribe("error-budget-agent", EventType.INCIDENT_CREATED, eb_handler)
        coord.subscribe("other-agent", EventType.INCIDENT_CREATED, other_handler)

        event = AgentEvent(
            event_type=EventType.INCIDENT_CREATED,
            source_agent="responder-agent",
            data={"severity": "critical"},
        )
        notified = await coord.publish_event(event)

        assert notified == 2
        assert len(received_by["error-budget-agent"]) == 1
        assert len(received_by["other-agent"]) == 1

    async def test_coordinator_unsubscribe(self, coord: AgentCoordinator):
        """After unsubscribing, handler no longer called."""
        received: list[AgentEvent] = []

        async def handler(event: AgentEvent) -> None:
            received.append(event)

        coord.subscribe("agent-a", EventType.ANOMALY_DETECTED, handler)

        # First publish — should be received
        await coord.publish_event(AgentEvent(
            event_type=EventType.ANOMALY_DETECTED,
            source_agent="monitor",
            data={"seq": 1},
        ))
        assert len(received) == 1

        # Unsubscribe
        coord.unsubscribe("agent-a", EventType.ANOMALY_DETECTED)

        # Second publish — should NOT be received
        await coord.publish_event(AgentEvent(
            event_type=EventType.ANOMALY_DETECTED,
            source_agent="monitor",
            data={"seq": 2},
        ))
        assert len(received) == 1  # Still 1, not 2


class TestCoordinatorPointToPoint:
    """Tests for AgentCoordinator point-to-point messaging."""

    async def test_coordinator_register_handler(self, coord: AgentCoordinator):
        """Register a message handler, send message, verify handler called."""
        calls: list[AgentMessage] = []

        async def handler(msg: AgentMessage) -> dict:
            calls.append(msg)
            return {"acknowledged": True}

        coord.register_handler("slo-agent", handler)

        msg = AgentMessage(
            from_agent="responder-agent",
            to_agent="slo-agent",
            query="get_affected_slos",
            params={"service": "payment-service"},
        )
        response = await coord.send(msg)

        assert len(calls) == 1
        assert calls[0].query == "get_affected_slos"
        assert response.from_agent == "slo-agent"
        assert response.data == {"acknowledged": True}
        assert response.error is None

    async def test_coordinator_unregister_handler(self, coord: AgentCoordinator):
        """After unregistering, handler is no longer called and error returned."""
        handler = AsyncMock(return_value={"ok": True})
        coord.register_handler("temp-agent", handler)

        # First send — handler called
        msg = AgentMessage(from_agent="caller", to_agent="temp-agent", query="ping")
        response1 = await coord.send(msg)
        assert response1.error is None
        assert handler.call_count == 1

        # Unregister
        coord.unregister_handler("temp-agent")

        # Second send — should get error, handler not called again
        response2 = await coord.send(msg)
        assert response2.error is not None
        assert "no registered handler" in response2.error
        assert handler.call_count == 1  # Still 1

    async def test_coordinator_send_no_handler(self, coord: AgentCoordinator):
        """Sending to an agent with no handler returns an error response."""
        msg = AgentMessage(
            from_agent="caller",
            to_agent="nonexistent-agent",
            query="status",
        )
        response = await coord.send(msg)

        assert response.error is not None
        assert "nonexistent-agent" in response.error

    async def test_multiple_agents_cross_communicate(self, coord: AgentCoordinator):
        """Two agents communicate via coordinator: agent A queries agent B, and vice versa."""
        agent_a_log: list[str] = []
        agent_b_log: list[str] = []

        async def agent_a_handler(msg: AgentMessage) -> dict:
            agent_a_log.append(f"received: {msg.query} from {msg.from_agent}")
            return {"agent": "A", "status": "healthy"}

        async def agent_b_handler(msg: AgentMessage) -> dict:
            agent_b_log.append(f"received: {msg.query} from {msg.from_agent}")
            return {"agent": "B", "budget": 0.95}

        coord.register_handler("agent-a", agent_a_handler)
        coord.register_handler("agent-b", agent_b_handler)

        # Agent B queries Agent A
        resp_a = await coord.send(AgentMessage(
            from_agent="agent-b",
            to_agent="agent-a",
            query="health_check",
        ))

        # Agent A queries Agent B
        resp_b = await coord.send(AgentMessage(
            from_agent="agent-a",
            to_agent="agent-b",
            query="budget_status",
        ))

        assert resp_a.error is None
        assert resp_a.data["agent"] == "A"
        assert resp_b.error is None
        assert resp_b.data["budget"] == 0.95

        assert len(agent_a_log) == 1
        assert "health_check" in agent_a_log[0]
        assert "agent-b" in agent_a_log[0]
        assert len(agent_b_log) == 1
        assert "budget_status" in agent_b_log[0]
        assert "agent-a" in agent_b_log[0]

    async def test_coordinator_subscriptions_property(self, coord: AgentCoordinator):
        """The subscriptions property returns current subscription state."""
        async def noop(event: AgentEvent) -> None:
            pass

        coord.subscribe("agent-a", EventType.ALERT_FIRED, noop)
        coord.subscribe("agent-b", EventType.ALERT_FIRED, noop)
        coord.subscribe("agent-c", EventType.INCIDENT_CREATED, noop)

        subs = coord.subscriptions
        assert set(subs["alert.fired"]) == {"agent-a", "agent-b"}
        assert subs["incident.created"] == ["agent-c"]

    async def test_coordinator_recent_messages(self, coord: AgentCoordinator):
        """Recent messages property tracks point-to-point message history."""
        handler = AsyncMock(return_value={})
        coord.register_handler("target", handler)

        for i in range(5):
            await coord.send(AgentMessage(
                from_agent="sender",
                to_agent="target",
                query=f"query-{i}",
            ))

        recent = coord.recent_messages()
        assert len(recent) == 5
        assert recent[0].query == "query-0"
        assert recent[4].query == "query-4"


# ===========================================================================
# Resilience Tests
# ===========================================================================


class TestBusResilience:
    """Resilience and stress tests."""

    async def test_rapid_publish_many_events(self, bus: InMemoryBus):
        """Publish 100 events rapidly, all delivered to subscriber."""
        received: list[BusMessage] = []

        async def handler(msg: BusMessage) -> dict:
            received.append(msg)
            return {}

        bus.subscribe("stress-topic", handler)

        for i in range(100):
            await bus.publish("stress-topic", {"seq": i}, sender="stress-sender")

        assert len(received) == 100
        # Verify ordering is preserved
        for i, msg in enumerate(received):
            assert msg.payload["seq"] == i

    async def test_concurrent_subscribe_publish(self, bus: InMemoryBus):
        """Subscribe and publish from different asyncio tasks simultaneously."""
        received: list[BusMessage] = []
        publish_done = asyncio.Event()

        async def handler(msg: BusMessage) -> dict:
            received.append(msg)
            return {}

        async def publisher():
            """Publish 50 events."""
            for i in range(50):
                await bus.publish("concurrent-topic", {"seq": i}, sender="pub-task")
            publish_done.set()

        async def late_subscriber():
            """Subscribe after a brief yield, then publish 50 more."""
            await asyncio.sleep(0)  # Yield control
            bus.subscribe("concurrent-topic", handler)
            for i in range(50, 100):
                await bus.publish("concurrent-topic", {"seq": i}, sender="sub-task")

        # Subscribe with first handler before tasks start
        bus.subscribe("concurrent-topic", handler)

        # Run publisher and late_subscriber concurrently
        await asyncio.gather(publisher(), late_subscriber())

        # First handler receives all 100 events
        # Late subscriber's handler receives the 50 events published after it subscribed
        # Total: 100 (first handler) + 50 (late handler) = 150
        assert len(received) >= 100  # At least all 100 from the first handler

    async def test_rapid_coordinator_events(self, coord: AgentCoordinator):
        """Coordinator handles 100 rapid events across multiple event types."""
        alert_count = 0
        incident_count = 0

        async def alert_handler(event: AgentEvent) -> None:
            nonlocal alert_count
            alert_count += 1

        async def incident_handler(event: AgentEvent) -> None:
            nonlocal incident_count
            incident_count += 1

        coord.subscribe("monitor", EventType.ALERT_FIRED, alert_handler)
        coord.subscribe("responder-agent", EventType.INCIDENT_CREATED, incident_handler)

        # Publish 50 alerts and 50 incidents
        for i in range(50):
            await coord.publish_event(AgentEvent(
                event_type=EventType.ALERT_FIRED,
                source_agent="monitor",
                data={"seq": i},
            ))
            await coord.publish_event(AgentEvent(
                event_type=EventType.INCIDENT_CREATED,
                source_agent="responder-agent",
                data={"seq": i},
            ))

        assert alert_count == 50
        assert incident_count == 50

        # Event log is capped at 100
        assert len(coord.recent_events()) == 100

    async def test_message_log_trimmed_at_200(self, bus: InMemoryBus):
        """Bus trims internal message log at 200 entries."""
        async def noop(msg: BusMessage) -> dict:
            return {}

        bus.register_handler("target", noop)

        for i in range(250):
            await bus.send(BusMessage(
                from_agent="sender",
                to_agent="target",
                topic="trim-test",
                payload={"seq": i},
            ))

        # Internal log capped at 200
        assert len(bus._message_log) == 200
        # recent_messages returns last 50
        recent = bus.recent_messages()
        assert len(recent) == 50
        # The last message should have seq=249
        assert recent[-1].payload["seq"] == 249

    async def test_sync_handler_works_on_bus(self, bus: InMemoryBus):
        """Bus supports both sync and async handlers."""
        received: list[BusMessage] = []

        def sync_handler(msg: BusMessage) -> dict:
            received.append(msg)
            return {"sync": True}

        bus.register_handler("sync-agent", sync_handler)

        msg = BusMessage(
            from_agent="caller",
            to_agent="sync-agent",
            topic="test",
            payload={"hello": "world"},
        )
        response = await bus.send(msg)

        assert len(received) == 1
        assert response.error is None
        assert response.data == {"sync": True}

    async def test_sync_subscriber_works_on_bus(self, bus: InMemoryBus):
        """Bus supports sync subscriber handlers for pub/sub."""
        received: list[BusMessage] = []

        def sync_sub(msg: BusMessage) -> dict:
            received.append(msg)
            return {}

        bus.subscribe("sync-topic", sync_sub)
        await bus.publish("sync-topic", {"data": 1})

        assert len(received) == 1
        assert received[0].payload == {"data": 1}
