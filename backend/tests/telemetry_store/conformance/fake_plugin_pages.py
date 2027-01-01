"""The fake plugin with alert events on its alert, as only the SLO agent's burn alert may carry them: a channel that
keeps an alert open would be woken by it (test_pages.py)."""

from __future__ import annotations

import dataclasses
from collections.abc import Mapping

from agenttel_server.agents.memory import AgentMemory
from agenttel_server.platform.alert_events import AlertEvent
from tests.telemetry_store.conformance.fake_plugin import BurnAlert, RouteWatcher, _plugin

AGENT_API_VERSION = 1


class PagingBurnAlert(BurnAlert):
    def __init__(self, memory: AgentMemory, params: Mapping[str, object]) -> None:
        super().__init__(memory, params)
        event = AlertEvent(
            action="trigger", dedup_key=self.key, severity="critical", summary="A route is failing",
            source=str(params["service"]),
        )
        self._alert = dataclasses.replace(self._alert, page=(event,))


class PagesWithItsAlert(RouteWatcher):
    def alert(self, params: Mapping[str, object]) -> BurnAlert:
        return PagingBurnAlert(self.memory, params)


register = _plugin(PagesWithItsAlert)
