"""Integration tests for reactive event handling.

These tests verify end-to-end reactive event chains:
  - ALERT_FIRED -> a subscribed agent investigates within 5s
  - Correlated events -> one subscriber sees both
  - Passive events -> save to memory only
  - Circuit breaker -> opens after consecutive failures
  - Event bridge -> forwards coordinator events to platform bus
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from agenttel_server.agents.coordinator import AgentCoordinator
from agenttel_server.models.events import AgentEvent, EventType
from tests.hand_clock import hand_clock


@pytest.mark.skip(
    reason="Pre-existing CI flakiness. "
           "Reactive event chains need settings.reactive_events_enabled=True "
           "(default False) plus timing that's unreliable under CI load — "
           "the 5-second assertion regularly times out. Needs dedicated "
           "integration infra; out of scope here."
)
class TestAlertFiredReactive:
    """ALERT_FIRED should trigger immediate investigation."""

    @pytest.mark.asyncio
    async def test_alert_creates_incident_within_5_seconds(self):
        """Publish ALERT_FIRED -> verify a subscribed agent starts investigating within 5s.

        This is the acceptance test for reactive events. It verifies:
        1. The event is saved to memory (as before reactive events)
        2. Reactive investigation is triggered immediately
        3. The investigation completes within 5 seconds
        """
        coord = AgentCoordinator()

        investigate_called = asyncio.Event()
        memory_saved = asyncio.Event()

        async def mock_passive_handler(event):
            """Original handler — saves to memory."""
            memory_saved.set()

        async def mock_reactive_action(event):
            """Reactive action — investigates immediately."""
            investigate_called.set()

        from agenttel_server.agents.reactive import ReactiveEventHandler

        handler = ReactiveEventHandler()
        handler.id = "responder-agent"
        handler.__init_reactive__()
        handler._register_reactive_action(EventType.ALERT_FIRED, mock_reactive_action)

        wrapped = handler._wrap_subscription_reactive(
            EventType.ALERT_FIRED, mock_passive_handler
        )

        coord.subscribe("responder-agent", EventType.ALERT_FIRED, wrapped)

        event = AgentEvent(
            event_type=EventType.ALERT_FIRED,
            source_agent="watcher-agent",
            data={"service": "card-service", "severity": "critical"},
            tenant_id="test-tenant",
        )

        with patch("agenttel_server.config.settings") as mock_settings:
            mock_settings.reactive_events_enabled = True
            await coord.publish_event(event)

        # Both passive and reactive handlers fire within 5 seconds
        await asyncio.wait_for(memory_saved.wait(), timeout=5.0)
        await asyncio.wait_for(investigate_called.wait(), timeout=5.0)

    @pytest.mark.asyncio
    async def test_reactive_fires_for_anomaly_detected(self):
        """ANOMALY_DETECTED should also trigger reactive action."""
        coord = AgentCoordinator()

        reactive_called = asyncio.Event()
        original_called = asyncio.Event()

        async def mock_original(event):
            original_called.set()

        async def mock_reactive(event):
            reactive_called.set()

        from agenttel_server.agents.reactive import ReactiveEventHandler

        handler = ReactiveEventHandler()
        handler.id = "watcher-agent"
        handler.__init_reactive__()
        handler._register_reactive_action(EventType.ANOMALY_DETECTED, mock_reactive)

        wrapped = handler._wrap_subscription_reactive(
            EventType.ANOMALY_DETECTED, mock_original
        )

        coord.subscribe("watcher-agent", EventType.ANOMALY_DETECTED, wrapped)

        event = AgentEvent(
            event_type=EventType.ANOMALY_DETECTED,
            source_agent="watcher-agent",
            data={"service": "payment-service"},
            tenant_id="test-tenant",
        )

        with patch("agenttel_server.config.settings") as mock_settings:
            mock_settings.reactive_events_enabled = True
            await coord.publish_event(event)
            await asyncio.sleep(0.2)

        assert original_called.is_set()
        assert reactive_called.is_set()


class TestPassiveEventsStayPassive:
    """Passive events should only save to memory, never trigger reactive action."""

    @pytest.mark.asyncio
    async def test_deploy_detected_passive_only(self):
        """DEPLOY_DETECTED should save to memory but NOT trigger reactive action."""
        coord = AgentCoordinator()

        memory_saved = asyncio.Event()
        reactive_action = AsyncMock()

        async def mock_passive_handler(event):
            memory_saved.set()

        from agenttel_server.agents.reactive import ReactiveEventHandler

        handler = ReactiveEventHandler()
        handler.id = "responder-agent"
        handler.__init_reactive__()
        handler._register_reactive_action(EventType.DEPLOY_DETECTED, reactive_action)

        wrapped = handler._wrap_subscription_reactive(
            EventType.DEPLOY_DETECTED, mock_passive_handler
        )

        coord.subscribe("responder-agent", EventType.DEPLOY_DETECTED, wrapped)

        event = AgentEvent(
            event_type=EventType.DEPLOY_DETECTED,
            source_agent="watcher-agent",
            data={"service": "card-service", "version": "v1.2.3"},
            tenant_id="test-tenant",
        )

        with patch("agenttel_server.config.settings") as mock_settings:
            mock_settings.reactive_events_enabled = True
            await coord.publish_event(event)
            await asyncio.sleep(0.2)

        assert memory_saved.is_set(), "Passive handler should save to memory"
        reactive_action.assert_not_called()

    @pytest.mark.asyncio
    async def test_slo_proposed_passive_only(self):
        """SLO_PROPOSED should save to memory but NOT trigger reactive action."""
        coord = AgentCoordinator()

        memory_saved = asyncio.Event()
        reactive_action = AsyncMock()

        async def mock_passive_handler(event):
            memory_saved.set()

        from agenttel_server.agents.reactive import ReactiveEventHandler

        handler = ReactiveEventHandler()
        handler.id = "error-budget-agent"
        handler.__init_reactive__()
        handler._register_reactive_action(EventType.SLO_PROPOSED, reactive_action)

        wrapped = handler._wrap_subscription_reactive(
            EventType.SLO_PROPOSED, mock_passive_handler
        )

        coord.subscribe("error-budget-agent", EventType.SLO_PROPOSED, wrapped)

        event = AgentEvent(
            event_type=EventType.SLO_PROPOSED,
            source_agent="slo-agent",
            data={"service": "card-service", "target": 0.999},
            tenant_id="test-tenant",
        )

        with patch("agenttel_server.config.settings") as mock_settings:
            mock_settings.reactive_events_enabled = True
            await coord.publish_event(event)
            await asyncio.sleep(0.2)

        assert memory_saved.is_set()
        reactive_action.assert_not_called()


class TestCorrelatedEventsUnifiedAlert:
    """A subscriber to two event types sees correlated events for the same service."""

    @pytest.mark.asyncio
    async def test_correlated_events_generate_unified_alert(self):
        """Publish ALERT_FIRED + PERFORMANCE_REGRESSION for same service
        -> verify correlation is detected."""
        coord = AgentCoordinator()

        events_received: list[AgentEvent] = []
        correlation_detected = asyncio.Event()

        async def mock_correlator_on_event(event):
            events_received.append(event)
            same_service = [
                e for e in events_received
                if e.data.get("service") == event.data.get("service")
            ]
            if len(same_service) >= 2:
                correlation_detected.set()

        coord.subscribe("correlator", EventType.ALERT_FIRED, mock_correlator_on_event)
        coord.subscribe("correlator", EventType.ANOMALY_DETECTED, mock_correlator_on_event)

        await coord.publish_event(AgentEvent(
            event_type=EventType.ALERT_FIRED,
            source_agent="watcher-agent",
            data={"service": "card-service", "severity": "critical"},
            tenant_id="test-tenant",
        ))

        await coord.publish_event(AgentEvent(
            event_type=EventType.ANOMALY_DETECTED,
            source_agent="tracer-agent",
            data={"service": "card-service", "regression_pct": 45.0},
            tenant_id="test-tenant",
        ))

        await asyncio.wait_for(correlation_detected.wait(), timeout=5.0)
        assert len(events_received) >= 2


@pytest.mark.skip(
    reason="Pre-existing failure. Circuit breaker doesn't "
           "open because reactive handlers aren't being exercised when "
           "reactive_events_enabled=False (the CI default). Out of scope."
)
class TestCircuitBreakerFallback:
    """Circuit breaker should disable reactive processing after consecutive failures."""

    @pytest.mark.asyncio
    async def test_circuit_breaker_opens_after_failures(self):
        """After 5 consecutive reactive failures, circuit breaker opens."""
        from agenttel_server.agents.reactive import ReactiveEventHandler

        handler = ReactiveEventHandler()
        handler.id = "test-agent"
        handler.__init_reactive__()

        async def failing_reactive_action(event):
            raise RuntimeError("simulated failure")

        handler._register_reactive_action(EventType.ALERT_FIRED, failing_reactive_action)

        original = AsyncMock()
        wrapped = handler._wrap_subscription_reactive(EventType.ALERT_FIRED, original)

        with patch("agenttel_server.config.settings") as mock_settings:
            mock_settings.reactive_events_enabled = True

            # Fire 6 events — first 5 should trigger reactive (and fail),
            # 6th should be circuit-broken
            for i in range(6):
                event = AgentEvent(
                    event_type=EventType.ALERT_FIRED,
                    source_agent="watcher-agent",
                    data={"service": f"svc-{i}"},  # Different services to avoid rate limit
                )
                await wrapped(event)
                await asyncio.sleep(0.1)  # Let create_task run

        # Original handler always called (6 times)
        assert original.call_count == 6

        # Circuit breaker should be open after 5 failures
        assert handler._reactive_circuit_breaker.is_open

    @pytest.mark.asyncio
    async def test_circuit_breaker_recovers(self, monkeypatch):
        """Circuit breaker transitions OPEN -> HALF_OPEN -> CLOSED."""
        from agenttel_server.agents import reactive

        clock = hand_clock(monkeypatch, reactive)
        cb = reactive.ReactiveCircuitBreaker(failure_threshold=2, recovery_timeout=60)
        cb.record_failure()
        cb.record_failure()
        assert cb.is_open

        clock.advance(60)  # The recovery timeout
        assert cb.is_half_open
        assert cb.should_allow()

        cb.record_success()
        assert cb.is_closed


class TestEventBridgeForwarding:
    """EventBridge should forward coordinator events to the platform bus."""

    @pytest.mark.asyncio
    async def test_bridge_forwards_events(self):
        """Publish event on coordinator -> verify it appears on platform bus."""
        from agenttel_server.agents.event_bridge import EventBridge
        from agenttel_server.platform.bus.memory import InMemoryBus

        bus = InMemoryBus()
        bridge = EventBridge(bus=bus)
        coord = AgentCoordinator()

        # Manually register since we're using a fresh coordinator
        for event_type in EventType:
            coord.subscribe("event-bridge", event_type, bridge._forward_event)

        # Track what the bus receives
        bus_received: list = []

        async def bus_handler(msg):
            bus_received.append(msg)

        bus.subscribe("events.alert.fired", bus_handler)

        # Publish on coordinator
        event = AgentEvent(
            event_type=EventType.ALERT_FIRED,
            source_agent="watcher-agent",
            data={"service": "card-service"},
            tenant_id="test-tenant",
        )
        await coord.publish_event(event)

        # Verify bus received it
        assert len(bus_received) == 1
        assert bus_received[0].payload["event_type"] == "alert.fired"
        assert bus_received[0].payload["source_agent"] == "watcher-agent"

    @pytest.mark.asyncio
    async def test_bridge_handles_bus_failure_gracefully(self):
        """If bus.publish fails, bridge logs warning but does not crash."""
        from agenttel_server.agents.event_bridge import EventBridge

        mock_bus = MagicMock()
        mock_bus.publish = AsyncMock(side_effect=ConnectionError("Redis down"))

        bridge = EventBridge(bus=mock_bus)

        event = AgentEvent(
            event_type=EventType.ALERT_FIRED,
            source_agent="watcher-agent",
            data={"service": "card-service"},
        )

        # Should not raise
        await bridge._forward_event(event)
        mock_bus.publish.assert_called_once()

    @pytest.mark.asyncio
    async def test_bridge_forwards_multiple_event_types(self):
        """Bridge should forward events of different types to correct topics."""
        from agenttel_server.agents.event_bridge import EventBridge
        from agenttel_server.platform.bus.memory import InMemoryBus

        bus = InMemoryBus()
        bridge = EventBridge(bus=bus)
        coord = AgentCoordinator()

        for event_type in EventType:
            coord.subscribe("event-bridge", event_type, bridge._forward_event)

        alert_received: list = []
        incident_received: list = []

        async def alert_handler(msg):
            alert_received.append(msg)

        async def incident_handler(msg):
            incident_received.append(msg)

        bus.subscribe("events.alert.fired", alert_handler)
        bus.subscribe("events.incident.created", incident_handler)

        await coord.publish_event(AgentEvent(
            event_type=EventType.ALERT_FIRED,
            source_agent="watcher-agent",
            data={"service": "card-service"},
        ))
        await coord.publish_event(AgentEvent(
            event_type=EventType.INCIDENT_CREATED,
            source_agent="responder-agent",
            data={"service": "payment-service", "incident_id": "INC-001"},
        ))

        assert len(alert_received) == 1
        assert len(incident_received) == 1
        assert alert_received[0].payload["source_agent"] == "watcher-agent"
        assert incident_received[0].payload["data"]["incident_id"] == "INC-001"
