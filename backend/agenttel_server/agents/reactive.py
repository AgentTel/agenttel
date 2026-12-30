"""Reactive Event Handling — mixin for agents that react immediately to events.

Instead of saving events to memory and waiting for the next observe() cycle,
reactive agents trigger immediate investigation for critical event types.

Usage, as the Error Budget agent does it:
    class ErrorBudgetAgent(BaseAgent, ReactiveEventHandler):
        def __init__(self, ...):
            super().__init__(...)
            ReactiveEventHandler.__init_reactive__(self)
            self._register_reactive_action(
                EventType.INCIDENT_CREATED, self._reactive_recalculate_budget
            )
            coordinator.subscribe(
                self.id, EventType.INCIDENT_CREATED,
                self._wrap_subscription_reactive(EventType.INCIDENT_CREATED, self._on_incident_created),
            )
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from typing import Any

from agenttel_server.models.events import AgentEvent, EventType

logger = logging.getLogger(__name__)


class EventReactivity(str, Enum):
    """Whether an event type triggers immediate action or just saves to memory."""
    REACTIVE = "reactive"    # Save to memory AND trigger immediate action
    PASSIVE = "passive"      # Save to memory only (V1 behavior)


@dataclass
class ReactivePolicy:
    """Policy for how an agent should handle a specific event type."""
    reactivity: EventReactivity
    # Min interval between reactive actions per service; 0 holds none back, for events each of which says
    # something new that a subscriber must act on
    rate_limit_seconds: float = 300.0
    description: str = ""


# Canonical event policies — which events trigger immediate action
REACTIVE_EVENT_POLICIES: dict[Enum, ReactivePolicy] = {
    # REACTIVE: these events trigger immediate agent action
    EventType.ALERT_FIRED: ReactivePolicy(
        reactivity=EventReactivity.REACTIVE,
        rate_limit_seconds=300.0,
        description="Subscribed agents investigate immediately",
    ),
    EventType.INCIDENT_CREATED: ReactivePolicy(
        reactivity=EventReactivity.REACTIVE,
        rate_limit_seconds=300.0,
        description="Subscribed agents recalculate immediately",
    ),
    EventType.ANOMALY_DETECTED: ReactivePolicy(
        reactivity=EventReactivity.REACTIVE,
        rate_limit_seconds=300.0,
        description="Anomaly detected — immediate correlation",
    ),
    # Each burn event is one alert opening or closing, sent once (the SLO agent's alert stamps and clear waits
    # space them out), and several on one service come back to back: one clear publishes an event per SLO and
    # severity, the last ending the outage. Held back by service, a subscriber would miss the one that ends it.
    EventType.SLO_BURN_ALERT_FIRED: ReactivePolicy(
        reactivity=EventReactivity.REACTIVE,
        rate_limit_seconds=0.0,
        description="An SLO's burn-rate alert went out: subscribed agents act on it immediately",
    ),
    EventType.SLO_BURN_CLEARED: ReactivePolicy(
        reactivity=EventReactivity.REACTIVE,
        rate_limit_seconds=0.0,
        description="That alert stopped firing: subscribed agents close what they opened for it",
    ),

    # PASSIVE: these events save to memory only (V1 behavior)
    EventType.BUDGET_ZONE_CHANGED: ReactivePolicy(
        reactivity=EventReactivity.PASSIVE,
        description="Not urgent — next observe() cycle handles it",
    ),
    EventType.DEPLOY_DETECTED: ReactivePolicy(
        reactivity=EventReactivity.PASSIVE,
        description="All agents save deploy context — no immediate action",
    ),
    EventType.SLO_PROPOSED: ReactivePolicy(
        reactivity=EventReactivity.PASSIVE,
        description="Error Budget updates on next cycle",
    ),
    EventType.SLO_TARGET_CHANGED: ReactivePolicy(
        reactivity=EventReactivity.PASSIVE,
        description="Recalculate on next cycle",
    ),
    EventType.CARDINALITY_WARNING: ReactivePolicy(
        reactivity=EventReactivity.PASSIVE,
        description="Telemetry cap hit — operator visibility; no agent action",
    ),
}


def register_event_policies(policies: Mapping[Enum, ReactivePolicy]) -> None:
    """How a plugin's own event types are handled, from its ``register(ctx)``. An event
    type with no policy is passive."""
    for event_type, policy in policies.items():
        REACTIVE_EVENT_POLICIES.setdefault(event_type, policy)


class ReactiveCircuitBreaker:
    """Circuit breaker for reactive event processing.

    If an agent fails to process N consecutive reactive events, the breaker
    opens and reactive processing falls back to passive (save-to-memory only).
    After recovery_timeout seconds, the breaker half-opens and allows one
    reactive attempt. If it succeeds, the breaker closes. If it fails, it
    reopens.

    States:
      CLOSED  — reactive processing active (normal)
      OPEN    — reactive processing disabled (fallback to passive)
      HALF_OPEN — one reactive attempt allowed (testing recovery)
    """

    def __init__(
        self,
        failure_threshold: int = 5,
        recovery_timeout: float = 300.0,
    ) -> None:
        self._failure_threshold = failure_threshold
        self._recovery_timeout = recovery_timeout
        self._consecutive_failures = 0
        self._last_failure_time: float = 0.0
        self._state = "CLOSED"

    @property
    def is_closed(self) -> bool:
        return self._state == "CLOSED"

    @property
    def is_open(self) -> bool:
        if self._state == "OPEN":
            # Check if recovery timeout elapsed — transition to HALF_OPEN
            if time.monotonic() - self._last_failure_time >= self._recovery_timeout:
                self._state = "HALF_OPEN"
                logger.info("Circuit breaker transitioning to HALF_OPEN")
                return False
            return True
        return False

    @property
    def is_half_open(self) -> bool:
        # Trigger potential state transition via is_open check
        if self._state == "OPEN":
            _ = self.is_open  # side-effect: may transition to HALF_OPEN
        return self._state == "HALF_OPEN"

    @property
    def state(self) -> str:
        # Refresh state (is_open has side effects)
        if self._state == "OPEN":
            _ = self.is_open
        return self._state

    def record_success(self) -> None:
        """Record a successful reactive processing."""
        self._consecutive_failures = 0
        if self._state == "HALF_OPEN":
            self._state = "CLOSED"
            logger.info("Circuit breaker CLOSED — reactive processing restored")
        elif self._state != "CLOSED":
            self._state = "CLOSED"

    def record_failure(self) -> None:
        """Record a failed reactive processing."""
        self._consecutive_failures += 1
        self._last_failure_time = time.monotonic()
        if self._consecutive_failures >= self._failure_threshold:
            self._state = "OPEN"
            logger.warning(
                "Circuit breaker OPEN — %d consecutive failures, "
                "falling back to passive mode for %ds",
                self._consecutive_failures,
                int(self._recovery_timeout),
            )

    def should_allow(self) -> bool:
        """Whether reactive processing should be attempted."""
        return self.is_closed or self.is_half_open

    def reset(self) -> None:
        """Force reset to CLOSED state."""
        self._consecutive_failures = 0
        self._last_failure_time = 0.0
        self._state = "CLOSED"


@dataclass
class ReactiveMetrics:
    """Lightweight metrics for reactive event processing.

    In production, these would be Prometheus counters/histograms. For now
    they are in-memory counters accessible via API for observability.
    """
    events_processed_total: dict[str, int] = field(default_factory=dict)
    # key: f"{event_type}:{agent_id}"
    events_reactive_total: dict[str, int] = field(default_factory=dict)
    events_passive_total: dict[str, int] = field(default_factory=dict)
    events_rate_limited_total: dict[str, int] = field(default_factory=dict)
    events_circuit_broken_total: dict[str, int] = field(default_factory=dict)
    reaction_times: list[dict[str, Any]] = field(default_factory=list)
    # [{event_type, agent_id, service, reaction_time_seconds, timestamp}]

    def record_processed(self, event_type: str, agent_id: str) -> None:
        key = f"{event_type}:{agent_id}"
        self.events_processed_total[key] = self.events_processed_total.get(key, 0) + 1

    def record_reactive(self, event_type: str, agent_id: str) -> None:
        key = f"{event_type}:{agent_id}"
        self.events_reactive_total[key] = self.events_reactive_total.get(key, 0) + 1

    def record_passive(self, event_type: str, agent_id: str) -> None:
        key = f"{event_type}:{agent_id}"
        self.events_passive_total[key] = self.events_passive_total.get(key, 0) + 1

    def record_rate_limited(self, event_type: str, agent_id: str) -> None:
        key = f"{event_type}:{agent_id}"
        self.events_rate_limited_total[key] = self.events_rate_limited_total.get(key, 0) + 1

    def record_circuit_broken(self, event_type: str, agent_id: str) -> None:
        key = f"{event_type}:{agent_id}"
        self.events_circuit_broken_total[key] = self.events_circuit_broken_total.get(key, 0) + 1

    def record_reaction_time(
        self, event_type: str, agent_id: str, service: str, seconds: float
    ) -> None:
        self.reaction_times.append({
            "event_type": event_type,
            "agent_id": agent_id,
            "service": service,
            "reaction_time_seconds": seconds,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        # Keep last 1000 reaction times
        if len(self.reaction_times) > 1000:
            self.reaction_times = self.reaction_times[-1000:]

    def summary(self) -> dict[str, Any]:
        """Return summary for API/observability."""
        avg_reaction = 0.0
        if self.reaction_times:
            avg_reaction = sum(
                r["reaction_time_seconds"] for r in self.reaction_times
            ) / len(self.reaction_times)
        return {
            "total_processed": sum(self.events_processed_total.values()),
            "total_reactive": sum(self.events_reactive_total.values()),
            "total_passive": sum(self.events_passive_total.values()),
            "total_rate_limited": sum(self.events_rate_limited_total.values()),
            "total_circuit_broken": sum(self.events_circuit_broken_total.values()),
            "avg_reaction_time_seconds": round(avg_reaction, 3),
            "reaction_time_samples": len(self.reaction_times),
        }


# Singleton metrics instance
reactive_metrics = ReactiveMetrics()


class ReactiveEventHandler:
    """Mixin for agents that react immediately to critical events.

    Wraps coordinator subscriptions so that after the original handler
    completes (save to memory), reactive logic fires for REACTIVE events.

    Provides:
      - _wrap_subscription_reactive(): wrap a subscription with reactive behavior
      - _register_reactive_action(): register reactive action for an event type
      - Rate limiting per (agent_id, event_type, service), unless the event's policy has none
      - Circuit breaker for consecutive failures
      - Metrics collection

    Usage: see the module docstring. The action and the wrapped handler are the
    agent's own methods; register an action only for an event the agent subscribes to.
    """

    def __init_reactive__(self) -> None:
        """Initialize reactive state. Call from agent __init__."""
        self._reactive_last_fired: dict[str, float] = {}
        # key: f"{agent_id}:{event_type}:{service}" -> monotonic timestamp
        self._reactive_circuit_breaker = ReactiveCircuitBreaker(
            failure_threshold=5, recovery_timeout=300.0
        )
        self._reactive_actions: dict[Enum, Callable] = {}
        self._reactive_tasks: list[asyncio.Task] = []

    def _register_reactive_action(
        self,
        event_type: Enum,
        action: Callable[[AgentEvent], Coroutine[Any, Any, None]],
    ) -> None:
        """Register a reactive action for a specific event type.

        The action is an async callable that receives the AgentEvent and
        performs immediate investigation/processing.
        """
        self._reactive_actions[event_type] = action

    def _wrap_subscription_reactive(
        self,
        event_type: Enum,
        original_handler: Callable[[AgentEvent], Coroutine[Any, Any, None]],
    ) -> Callable[[AgentEvent], Coroutine[Any, Any, None]]:
        """Wrap an event handler with reactive behavior.

        Returns a new handler that:
          1. Calls the original handler (save to memory — always)
          2. If event policy is REACTIVE and feature flag enabled:
             a. Check rate limit
             b. Check circuit breaker
             c. Fire-and-forget reactive action via asyncio.create_task()

        Use the returned handler when calling coordinator.subscribe().
        """
        agent_id = getattr(self, "id", "unknown")

        async def wrapped_handler(event: AgentEvent) -> None:
            # Step 1: Always call original handler (save to memory)
            await original_handler(event)

            reactive_metrics.record_processed(event.event_type.value, agent_id)

            # Step 2: Check if reactive processing is enabled
            from agenttel_server.config import settings
            if not settings.reactive_events_enabled:
                reactive_metrics.record_passive(event.event_type.value, agent_id)
                return

            # Step 3: Check event policy
            policy = REACTIVE_EVENT_POLICIES.get(event.event_type)
            if policy is None or policy.reactivity == EventReactivity.PASSIVE:
                reactive_metrics.record_passive(event.event_type.value, agent_id)
                return

            # Step 4: Check if reactive action registered for this event type
            reactive_action = self._reactive_actions.get(event.event_type)
            if reactive_action is None:
                reactive_metrics.record_passive(event.event_type.value, agent_id)
                return

            # Step 5: Check circuit breaker
            if not self._reactive_circuit_breaker.should_allow():
                reactive_metrics.record_circuit_broken(event.event_type.value, agent_id)
                logger.warning(
                    "Reactive: circuit breaker OPEN for %s — skipping reactive action for %s",
                    agent_id, event.event_type.value,
                )
                return

            # Step 6: Check rate limit
            service = str(event.data.get("service", event.data.get("service_name", "")))
            rate_key = f"{agent_id}:{event.event_type.value}:{service}"
            now = time.monotonic()
            last_fired = self._reactive_last_fired.get(rate_key, 0.0)
            if policy.rate_limit_seconds > 0 and now - last_fired < policy.rate_limit_seconds:
                reactive_metrics.record_rate_limited(event.event_type.value, agent_id)
                logger.debug(
                    "Reactive: rate limited %s for %s:%s (%.0fs remaining)",
                    agent_id, event.event_type.value, service,
                    policy.rate_limit_seconds - (now - last_fired),
                )
                return

            # Step 7: Fire reactive action (fire-and-forget)
            self._reactive_last_fired[rate_key] = now
            reactive_metrics.record_reactive(event.event_type.value, agent_id)

            logger.info(
                "Reactive: %s triggered for %s — service=%s",
                event.event_type.value, agent_id, service,
            )

            async def _run_reactive() -> None:
                start = time.monotonic()
                try:
                    await reactive_action(event)
                    elapsed = time.monotonic() - start
                    self._reactive_circuit_breaker.record_success()
                    reactive_metrics.record_reaction_time(
                        event.event_type.value, agent_id, service, elapsed,
                    )
                    logger.info(
                        "Reactive: %s for %s completed in %.1fs",
                        event.event_type.value, agent_id, elapsed,
                    )
                except Exception:
                    elapsed = time.monotonic() - start
                    self._reactive_circuit_breaker.record_failure()
                    logger.exception(
                        "Reactive: %s for %s FAILED after %.1fs",
                        event.event_type.value, agent_id, elapsed,
                    )

            task = asyncio.create_task(_run_reactive())
            self._reactive_tasks.append(task)
            # Cleanup completed tasks
            self._reactive_tasks = [t for t in self._reactive_tasks if not t.done()]

        return wrapped_handler

    def cancel_reactive_tasks(self) -> None:
        """Cancel all pending reactive tasks. Call from agent stop(), which is sync."""
        for task in self._reactive_tasks:
            if not task.done():
                task.cancel()
        self._reactive_tasks.clear()

    async def _cancel_reactive_tasks(self) -> None:
        self.cancel_reactive_tasks()
