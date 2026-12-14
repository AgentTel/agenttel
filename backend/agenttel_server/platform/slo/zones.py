"""The Error Budget agent's zone lines: one ladder for the agent's zones and the SLOs' status.

    budget left  > green ─── green    safe to deploy
                 > yellow ── yellow   deploy with care
                 > orange ── orange   deploy fixes only  ─┐ the SLO reads at_risk (status.py),
                 else ────── red      hold deploys       ─┘ breached once its budget is spent

So a budget is orange or red at or under ``at_risk_line``: the yellow line, or the green one where yellow
is over green, as the checks above run in that order. PUT .../thresholds saves a service's own lines only
in order (0 < orange < yellow < green < 1), so for those the line is the yellow one; yellow can be over green
only in lines saved before that check and in the agent's params, which nothing orders.

The lines are the agent's params (zone_green_threshold, zone_yellow_threshold, zone_orange_threshold),
each 50%, 25% or 10% when it isn't set, and a service can have its own
(PUT /api/error-budget/services/{service}/thresholds), kept in the agent's memory under
``override_key(service)``. The agent reads them from its own settings and memory (``zone_lines``), the
services' own read again from storage on each of its cycles, as another process may have saved them; an
SLO's status reads the same rows from storage (``zone_book``), once for each measurement, so a budget
the agent calls orange or red is never a healthy SLO.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import NamedTuple

# The agent whose lines these are, and the memory keys it keeps a service's own lines under.
ZONE_AGENT = "error-budget-agent"
OVERRIDE_PREFIX = "zone_thresholds_"


class ZoneLines(NamedTuple):
    """The green, yellow and orange lines, as shares of the budget left. At or under the orange line a
    budget is red."""

    green: float = 0.50
    yellow: float = 0.25
    orange: float = 0.10

    def zone(self, budget_remaining: float) -> str:
        """The zone of a budget with ``budget_remaining`` left: a line itself is the zone below it."""
        if budget_remaining > self.green:
            return "green"
        if budget_remaining > self.yellow:
            return "yellow"
        if budget_remaining > self.orange:
            return "orange"
        return "red"

    @property
    def at_risk_line(self) -> float:
        """The budget left at or under which the zone is orange or red: the yellow line, or the green one
        where it's lower (only in lines saved before PUT .../thresholds checked their order, or in the
        agent's params)."""
        return min(self.green, self.yellow)


DEFAULT_LINES = ZoneLines()


def override_key(service: object) -> str:
    """The agent's memory key for a service's own lines."""
    return f"{OVERRIDE_PREFIX}{service}"


def line_param(params: Mapping[str, object], key: str, default: float) -> float:
    """A line as the agent reads one, from its params or a service's own: a number or a numeric string,
    else ``default``."""
    try:
        return float(params.get(key, default))  # type: ignore[arg-type]
    except (ValueError, TypeError):
        return default


def zone_lines(params: Mapping[str, object], override: object = None) -> ZoneLines:
    """The lines from the agent's ``params``, under a service's own ``override`` where it has one: a dict
    of green, yellow and orange, a line it leaves out, or one that isn't a number, being the params'. An
    empty override, or one that isn't a dict, is no override."""
    green = line_param(params, "zone_green_threshold", DEFAULT_LINES.green)
    yellow = line_param(params, "zone_yellow_threshold", DEFAULT_LINES.yellow)
    orange = line_param(params, "zone_orange_threshold", DEFAULT_LINES.orange)
    if isinstance(override, dict) and override:
        return ZoneLines(
            line_param(override, "green", green),
            line_param(override, "yellow", yellow),
            line_param(override, "orange", orange),
        )
    return ZoneLines(green, yellow, orange)


@dataclass(frozen=True)
class ZoneBook:
    """A tenant's lines as the agent has them saved: its params, and the services' own lines by memory key."""

    params: Mapping[str, object] = field(default_factory=dict)
    overrides: Mapping[str, object] = field(default_factory=dict)

    def lines(self, service: object) -> ZoneLines:
        """A service's lines, as the agent reads them for it."""
        return zone_lines(self.params, self.overrides.get(override_key(service)) if service else None)


async def zone_book(tenant_id: str) -> ZoneBook:
    """A tenant's lines from storage: the agent's saved settings (agent_settings) and the services' own
    lines (agent_memory), so every process reads the ones the agent acts on."""
    # Imported here: storage's repositories read status.py, which reads this module.
    from agenttel_server.platform.storage import storage

    saved = (await storage.list_agent_settings(tenant_id)).get(ZONE_AGENT)
    overrides = await storage.load_agent_memory_prefix(ZONE_AGENT, tenant_id, OVERRIDE_PREFIX)
    return ZoneBook(params=dict(saved.params) if saved is not None else {}, overrides=overrides)
