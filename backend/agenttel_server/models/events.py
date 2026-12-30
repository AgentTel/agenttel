"""Typed event definitions for inter-agent communication.

``EventType`` holds what the core raises or listens for. A plugin with events of its own
declares them as a ``str`` Enum and calls ``register_event_types`` from its ``register(ctx)``;
the bus only reads an event type's ``.value``, so both kinds travel the same way.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum


class EventType(str, Enum):
    """The core's event types for the agent event bus."""

    ALERT_FIRED = "alert.fired"
    ANOMALY_DETECTED = "anomaly.detected"
    INCIDENT_CREATED = "incident.created"
    BUDGET_ZONE_CHANGED = "budget.zone_changed"
    SLO_TARGET_CHANGED = "slo.target_changed"
    SLO_PROPOSED = "slo.proposed"
    DEPLOY_DETECTED = "deploy.detected"
    CARDINALITY_WARNING = "telemetry.cardinality_warning"
    # One SLO's burn-rate alert went out, and later stopped firing: one event per SLO and severity.
    # Their data is in platform/slo/burn_events.py.
    SLO_BURN_ALERT_FIRED = "slo.burn_alert_fired"
    SLO_BURN_CLEARED = "slo.burn_cleared"


_plugin_event_types: list[Enum] = []


def register_event_types(event_types: Iterable[Enum]) -> None:
    """Add a plugin's own event types, so the event bridge forwards them too."""
    _plugin_event_types.extend(e for e in event_types if e not in _plugin_event_types)


def all_event_types() -> list[Enum]:
    """Every event type: the core's and the installed plugins'."""
    return [*EventType, *_plugin_event_types]


@dataclass
class AgentEvent:
    """A typed event published by an agent to the event bus."""

    event_type: Enum  # an EventType, or a plugin's own
    source_agent: str
    data: dict = field(default_factory=dict)
    timestamp: datetime = field(default_factory=lambda: datetime.now(timezone.utc))
    correlation_id: str = ""  # Links related events
    tenant_id: str = ""  # Tenant scope — auto-filled on publish
