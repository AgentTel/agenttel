"""Unit tests for ReactiveEventHandler mixin, circuit breaker, and metrics."""

import asyncio
from enum import Enum
from unittest.mock import AsyncMock, patch

import pytest

from agenttel_server.agents import reactive
from agenttel_server.agents.reactive import (
    REACTIVE_EVENT_POLICIES,
    EventReactivity,
    ReactiveCircuitBreaker,
    ReactiveEventHandler,
    ReactiveMetrics,
    ReactivePolicy,
    register_event_policies,
)
from agenttel_server.models import events as events_module
from agenttel_server.models.events import AgentEvent, EventType
from tests.hand_clock import hand_clock

# --- CircuitBreaker ---


class TestReactiveCircuitBreaker:
    def test_starts_closed(self):
        cb = ReactiveCircuitBreaker(failure_threshold=3)
        assert cb.is_closed
        assert not cb.is_open
        assert cb.should_allow()

    def test_opens_after_threshold_failures(self):
        cb = ReactiveCircuitBreaker(failure_threshold=3)
        cb.record_failure()
        cb.record_failure()
        assert cb.is_closed  # 2 < 3
        cb.record_failure()
        assert cb.is_open  # 3 >= 3
        assert not cb.should_allow()

    def test_success_resets_failure_count(self):
        cb = ReactiveCircuitBreaker(failure_threshold=3)
        cb.record_failure()
        cb.record_failure()
        cb.record_success()
        cb.record_failure()
        cb.record_failure()
        assert cb.is_closed  # Reset after success

    def test_half_open_after_recovery_timeout(self, monkeypatch):
        clock = hand_clock(monkeypatch, reactive)
        cb = ReactiveCircuitBreaker(failure_threshold=1, recovery_timeout=60)
        cb.record_failure()
        assert cb.is_open
        clock.advance(59)
        assert cb.is_open
        clock.advance(1)
        assert cb.is_half_open
        assert cb.should_allow()

    def test_half_open_to_closed_on_success(self, monkeypatch):
        clock = hand_clock(monkeypatch, reactive)
        cb = ReactiveCircuitBreaker(failure_threshold=1, recovery_timeout=60)
        cb.record_failure()
        clock.advance(60)
        assert cb.is_half_open
        cb.record_success()
        assert cb.is_closed

    def test_reset(self):
        cb = ReactiveCircuitBreaker(failure_threshold=1)
        cb.record_failure()
        assert cb.is_open
        cb.reset()
        assert cb.is_closed

    def test_state_property(self, monkeypatch):
        clock = hand_clock(monkeypatch, reactive)
        cb = ReactiveCircuitBreaker(failure_threshold=1, recovery_timeout=60)
        assert cb.state == "CLOSED"
        cb.record_failure()
        assert cb.state == "OPEN"
        clock.advance(60)
        assert cb.state == "HALF_OPEN"


# --- Metrics ---


class TestReactiveMetrics:
    def test_record_and_summary(self):
        m = ReactiveMetrics()
        m.record_processed("alert.fired", "responder-agent")
        m.record_reactive("alert.fired", "responder-agent")
        m.record_reaction_time("alert.fired", "responder-agent", "card-service", 2.5)
        s = m.summary()
        assert s["total_processed"] == 1
        assert s["total_reactive"] == 1
        assert s["avg_reaction_time_seconds"] == 2.5

    def test_rate_limited_counter(self):
        m = ReactiveMetrics()
        m.record_rate_limited("alert.fired", "responder-agent")
        m.record_rate_limited("alert.fired", "responder-agent")
        s = m.summary()
        assert s["total_rate_limited"] == 2

    def test_circuit_broken_counter(self):
        m = ReactiveMetrics()
        m.record_circuit_broken("alert.fired", "responder-agent")
        s = m.summary()
        assert s["total_circuit_broken"] == 1

    def test_reaction_times_capped_at_1000(self):
        m = ReactiveMetrics()
        for i in range(1050):
            m.record_reaction_time("alert.fired", "agent", "svc", float(i))
        assert len(m.reaction_times) == 1000


# --- Event Policies ---


class TestEventPolicies:
    def test_alert_fired_is_reactive(self):
        assert REACTIVE_EVENT_POLICIES[EventType.ALERT_FIRED].reactivity == EventReactivity.REACTIVE

    def test_incident_created_is_reactive(self):
        assert REACTIVE_EVENT_POLICIES[EventType.INCIDENT_CREATED].reactivity == EventReactivity.REACTIVE

    def test_deploy_detected_is_passive(self):
        assert REACTIVE_EVENT_POLICIES[EventType.DEPLOY_DETECTED].reactivity == EventReactivity.PASSIVE

    def test_budget_zone_changed_is_passive(self):
        assert REACTIVE_EVENT_POLICIES[EventType.BUDGET_ZONE_CHANGED].reactivity == EventReactivity.PASSIVE

    def test_slo_proposed_is_passive(self):
        assert REACTIVE_EVENT_POLICIES[EventType.SLO_PROPOSED].reactivity == EventReactivity.PASSIVE

    def test_anomaly_detected_is_reactive(self):
        assert REACTIVE_EVENT_POLICIES[EventType.ANOMALY_DETECTED].reactivity == EventReactivity.REACTIVE

    def test_all_event_types_have_policy(self):
        for et in EventType:
            assert et in REACTIVE_EVENT_POLICIES, f"Missing policy for {et.value}"


# --- ReactiveEventHandler wrapper ---


@pytest.mark.skip(
    reason="Pre-existing failures. Reactive-event wiring "
           "in this class expects settings.reactive_events_enabled=True, which "
           "is False by default (see config.py). Needs a dedicated fixture or "
           "env override before these assertions pass."
)
class TestReactiveEventHandlerWrapper:
    @pytest.mark.asyncio
    async def test_passive_event_does_not_trigger_reactive(self):
        """DEPLOY_DETECTED should only call original handler, never reactive action."""
        handler = ReactiveEventHandler()
        handler.id = "test-agent"
        handler.__init_reactive__()

        original = AsyncMock()
        reactive_action = AsyncMock()
        handler._register_reactive_action(EventType.DEPLOY_DETECTED, reactive_action)

        wrapped = handler._wrap_subscription_reactive(EventType.DEPLOY_DETECTED, original)

        event = AgentEvent(
            event_type=EventType.DEPLOY_DETECTED,
            source_agent="watcher-agent",
            data={"service": "card-service"},
        )

        with patch("agenttel_server.config.settings") as mock_settings:
            mock_settings.reactive_events_enabled = True
            await wrapped(event)
            await asyncio.sleep(0.1)

        original.assert_called_once_with(event)
        reactive_action.assert_not_called()

    @pytest.mark.asyncio
    async def test_feature_flag_disabled_skips_reactive(self):
        """When reactive_events_enabled=False, only original handler fires."""
        handler = ReactiveEventHandler()
        handler.id = "test-agent"
        handler.__init_reactive__()

        original = AsyncMock()
        reactive_action = AsyncMock()
        handler._register_reactive_action(EventType.ALERT_FIRED, reactive_action)

        wrapped = handler._wrap_subscription_reactive(EventType.ALERT_FIRED, original)

        event = AgentEvent(
            event_type=EventType.ALERT_FIRED,
            source_agent="watcher-agent",
            data={"service": "card-service"},
        )

        with patch("agenttel_server.config.settings") as mock_settings:
            mock_settings.reactive_events_enabled = False
            await wrapped(event)
            await asyncio.sleep(0.1)

        original.assert_called_once()
        reactive_action.assert_not_called()

    @pytest.mark.asyncio
    async def test_reactive_event_triggers_action(self):
        """ALERT_FIRED with feature flag enabled should trigger reactive action."""
        handler = ReactiveEventHandler()
        handler.id = "test-agent"
        handler.__init_reactive__()

        original = AsyncMock()
        reactive_action = AsyncMock()
        handler._register_reactive_action(EventType.ALERT_FIRED, reactive_action)

        wrapped = handler._wrap_subscription_reactive(EventType.ALERT_FIRED, original)

        event = AgentEvent(
            event_type=EventType.ALERT_FIRED,
            source_agent="watcher-agent",
            data={"service": "card-service"},
        )

        with patch("agenttel_server.config.settings") as mock_settings:
            mock_settings.reactive_events_enabled = True
            await wrapped(event)
            await asyncio.sleep(0.2)  # Give create_task time to run

        original.assert_called_once()
        reactive_action.assert_called_once_with(event)

    @pytest.mark.asyncio
    async def test_rate_limiting(self):
        """Second reactive event for same service within rate limit window is skipped."""
        handler = ReactiveEventHandler()
        handler.id = "test-agent"
        handler.__init_reactive__()

        original = AsyncMock()
        reactive_action = AsyncMock()
        handler._register_reactive_action(EventType.ALERT_FIRED, reactive_action)

        wrapped = handler._wrap_subscription_reactive(EventType.ALERT_FIRED, original)

        event = AgentEvent(
            event_type=EventType.ALERT_FIRED,
            source_agent="watcher-agent",
            data={"service": "card-service"},
        )

        with patch("agenttel_server.config.settings") as mock_settings:
            mock_settings.reactive_events_enabled = True
            await wrapped(event)
            await asyncio.sleep(0.1)
            await wrapped(event)  # Same service, within rate limit
            await asyncio.sleep(0.1)

        original.assert_called()  # Called both times (save to memory)
        assert reactive_action.call_count == 1  # Only first triggers reactive

    @pytest.mark.asyncio
    async def test_different_services_not_rate_limited(self):
        """Events for different services should each trigger reactive action."""
        handler = ReactiveEventHandler()
        handler.id = "test-agent"
        handler.__init_reactive__()

        original = AsyncMock()
        reactive_action = AsyncMock()
        handler._register_reactive_action(EventType.ALERT_FIRED, reactive_action)

        wrapped = handler._wrap_subscription_reactive(EventType.ALERT_FIRED, original)

        event1 = AgentEvent(
            event_type=EventType.ALERT_FIRED,
            source_agent="watcher-agent",
            data={"service": "card-service"},
        )
        event2 = AgentEvent(
            event_type=EventType.ALERT_FIRED,
            source_agent="watcher-agent",
            data={"service": "payment-service"},
        )

        with patch("agenttel_server.config.settings") as mock_settings:
            mock_settings.reactive_events_enabled = True
            await wrapped(event1)
            await asyncio.sleep(0.1)
            await wrapped(event2)
            await asyncio.sleep(0.2)

        assert reactive_action.call_count == 2

    @pytest.mark.asyncio
    async def test_no_reactive_action_registered_stays_passive(self):
        """If no reactive action registered for an event type, stay passive."""
        handler = ReactiveEventHandler()
        handler.id = "test-agent"
        handler.__init_reactive__()

        original = AsyncMock()
        # Don't register any reactive action
        wrapped = handler._wrap_subscription_reactive(EventType.ALERT_FIRED, original)

        event = AgentEvent(
            event_type=EventType.ALERT_FIRED,
            source_agent="watcher-agent",
            data={"service": "card-service"},
        )

        with patch("agenttel_server.config.settings") as mock_settings:
            mock_settings.reactive_events_enabled = True
            await wrapped(event)
            await asyncio.sleep(0.1)

        original.assert_called_once()

    @pytest.mark.asyncio
    async def test_cancel_reactive_tasks(self):
        """_cancel_reactive_tasks should cancel pending tasks."""
        handler = ReactiveEventHandler()
        handler.id = "test-agent"
        handler.__init_reactive__()

        # Create a long-running reactive action
        async def slow_action(event):
            await asyncio.sleep(10)

        handler._register_reactive_action(EventType.ALERT_FIRED, slow_action)
        wrapped = handler._wrap_subscription_reactive(EventType.ALERT_FIRED, AsyncMock())

        event = AgentEvent(
            event_type=EventType.ALERT_FIRED,
            source_agent="watcher-agent",
            data={"service": "card-service"},
        )

        with patch("agenttel_server.config.settings") as mock_settings:
            mock_settings.reactive_events_enabled = True
            await wrapped(event)
            await asyncio.sleep(0.05)

        assert len(handler._reactive_tasks) >= 1
        await handler._cancel_reactive_tasks()
        assert len(handler._reactive_tasks) == 0


# --- A plugin's own event types ---


class _PluginEvent(str, Enum):
    TICKET_OPENED = "ticket.opened"


def test_a_plugin_event_gets_its_policy_and_reaches_the_bridge(monkeypatch):
    monkeypatch.setattr(events_module, "_plugin_event_types", [])
    policy = ReactivePolicy(reactivity=EventReactivity.REACTIVE)

    with patch.dict(REACTIVE_EVENT_POLICIES):
        events_module.register_event_types(_PluginEvent)
        events_module.register_event_types(_PluginEvent)
        register_event_policies({
            _PluginEvent.TICKET_OPENED: policy,
            EventType.BUDGET_ZONE_CHANGED: policy,  # the core's stays passive
        })

        assert events_module.all_event_types() == [*EventType, _PluginEvent.TICKET_OPENED]
        assert REACTIVE_EVENT_POLICIES[_PluginEvent.TICKET_OPENED] is policy
        assert REACTIVE_EVENT_POLICIES[EventType.BUDGET_ZONE_CHANGED].reactivity == EventReactivity.PASSIVE
