"""A plugin made for these tests: a small agent that keeps every rule the suite checks, and a copy of it for each
rule, which breaks that rule and no other (__init__.py names the overlaps). It doesn't keep every rule AGENTS.md has
for an agent: its alert's words pass no checklist, it sends its own burn alert beside the SLO agent's, and its
actions say nothing of who worded them.

    RouteWatcher   observe  the burn alerts firing on the tenant's SLOs, routes whose requests stopped,
                            and each SLO's budget and its last hour in 5-minute pieces
                   decide   tell a person of each SLO that burns, for as long as someone hasn't been told
                   act      through the action gate
                   shows    insights, findings, and its log at GET /api/fake-plugin/log

The copy whose maths read an SLO's target is in fake_plugin_on_target.py, as a check that reads source files
would find it in the good one's.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from datetime import datetime, timedelta, timezone
from typing import ClassVar

from fastapi import APIRouter, HTTPException

from agenttel_server.agents.base import BaseAgent
from agenttel_server.agents.memory import AgentMemory
from agenttel_server.agents.registry import agent_registry
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction, AgentLogEntry
from agenttel_server.models.slo import SloBudget, SloDefinition
from agenttel_server.models.telemetry_store import OperationKey, SliBucket, SliSet
from agenttel_server.platform.actions import gate_action
from agenttel_server.platform.audit import audit_logger
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.gate_scope import gate_only
from agenttel_server.platform.notifications import (
    IN_APP,
    Alert,
    goes_to_channels,
    notification_service,
)
from agenttel_server.platform.policy import register_action_policy
from agenttel_server.platform.slo.definition import sli_counts
from agenttel_server.platform.slo.measure import measure_slos
from agenttel_server.platform.slo.reads import slo_key
from agenttel_server.platform.slo.windows import bad_ratio, burn_rate
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.series import floor_to
from agenttel_server.plugins import PluginContext

AGENT_API_VERSION = 1

AGENT_ID = "fake-agent"
ROUTE = "/api/fake-plugin/log"
BURNING = "tell_a_person_it_burns"
PIECE = timedelta(minutes=5)
HOUR = timedelta(hours=1)
QUIET = timedelta(minutes=10)
SHOWN = ("stopped", "last_hour", "budgets")  # what a cycle saw, kept for what the agent shows

Seen = dict[str, object]


class BurnAlert:
    """One SLO's alert, and who has it, kept in the agent's memory (``platform.notifications.OwedAlert``)."""

    def __init__(self, memory: AgentMemory, params: Mapping[str, object]) -> None:
        self._memory = memory
        self.key = f"told_{params['slo_id']}"
        self._alert = Alert(
            subject=f"{params['operation']} on {params['service']} is failing", body="Its budget is burning.",
            severity="critical", link=f"/slos/{params['slo_id']}",
        )

    def _told(self) -> dict[str, bool]:
        return dict(self._memory.get(self.key) or {})  # type: ignore[call-overload]

    def owed(self, to: str) -> Alert | None:
        return None if self._told().get(to) else self._alert

    async def still_wanted(self, to: str) -> bool:
        return True

    async def taken(self, to: str) -> bool:
        await self._memory.set(self.key, {**self._told(), to: True})
        return True

    async def not_sent(self, to: str) -> None:
        await self._memory.set(self.key, {**self._told(), to: False})


class RouteWatcher(BaseAgent):
    audits_own_actions = True
    shows: ClassVar[tuple[str, ...]] = SHOWN

    def __init__(self, runtime: object = None) -> None:
        super().__init__(AGENT_ID, "Route watcher", "Says which routes fail and which stopped", runtime)  # type: ignore[arg-type]
        self.memory = AgentMemory(self.id)

    async def observe(self) -> dict[str, object]:
        slos = await storage.list_slos()
        if not slos:
            return {}
        now = datetime.now(timezone.utc)
        return {
            "burning": await self.burning(slos, now), "stopped": await self.stopped(now),
            "last_hour": [piece for slo in slos for piece in await self.last_hour(slo, now)], "budgets": await self.budgets(slos, now),
        }

    async def burning(self, slos: list[SloDefinition], now: datetime) -> list[Seen]:
        """The SLOs with a critical or high burn alert firing: the table's, with its floor of bad requests."""
        measured = await measure_slos(get_tenant_id(), slos, now)
        return [
            self.about(slo) for slo in slos
            if slo.id in measured and any(goes_to_channels(alert["severity"]) for alert in measured[slo.id].alerts)
        ]

    def about(self, slo: SloDefinition) -> Seen:
        return {"slo_id": slo.id, "service": slo.service_name, "operation": slo.operation_name}

    async def stopped(self, now: datetime) -> list[Seen]:
        """The routes that had requests in the last hour and none in the last 10 minutes."""
        found: list[Seen] = []
        for service in await storage.list_services():
            for operation in await storage.get_operations(service.name):
                key = OperationKey(service.name, operation.name)
                earlier = await self.requests(key, now - HOUR, now - QUIET, now)
                lately = await self.requests(key, now - QUIET, now, now)
                if earlier and lately == 0:
                    found.append({
                        "service": key.service_name, "operation": key.operation_name,
                        "summary": f"{key.operation_name} on {key.service_name} stopped getting requests",
                    })
        return found

    async def requests(self, key: OperationKey, start: datetime, end: datetime, now: datetime) -> float | None:
        """What the key served, or None for one that serves nothing: its spans are calls out."""
        bucket = (await telemetry_store.sli_window(get_tenant_id(), [key], start, end, now=now))[key]
        return bucket.total if bucket.sli_set == SliSet.SERVED else None

    async def budgets(self, slos: list[SloDefinition], now: datetime) -> list[Seen]:
        measured = await measure_slos(get_tenant_id(), slos, now)
        return [{**self.about(slo), "budget_remaining": self.left(measured[slo.id].budget)} for slo in slos if slo.id in measured]

    def left(self, budget: SloBudget) -> float | None:
        return budget.budget_remaining if budget.has_data else None

    async def last_hour(self, slo: SloDefinition, now: datetime) -> list[Seen]:
        key = slo_key(slo)
        series = await telemetry_store.sli_series(get_tenant_id(), [key], now - HOUR, now, PIECE, with_latency=True, now=now)
        return [
            {**self.about(slo), "start": bucket.start.isoformat(), "end": (bucket.start + PIECE).isoformat(), **self.figures(slo, bucket)}
            for bucket in series[key].buckets
        ]

    def figures(self, slo: SloDefinition, bucket: SliBucket) -> Seen:
        counts = sli_counts(slo, bucket)
        bad = bad_ratio(counts)
        return {"sli": None if bad is None else 1 - bad, "burn_rate": burn_rate(counts, slo.objective)}

    async def reason(self, observations: dict[str, object]) -> dict[str, object]:
        await self.memory.set("shown", {name: observations[name] for name in self.shows})
        return observations

    def alert(self, params: Mapping[str, object]) -> BurnAlert:
        return BurnAlert(self.memory, params)

    async def decide(self, analysis: dict[str, object]) -> list[AgentAction]:
        burning: list[Seen] = analysis["burning"]  # type: ignore[assignment]
        still = {self.alert(params).key for params in burning}
        for key in self.memory.keys_with_prefix("told_"):
            if key not in still:
                await self.memory.set(key, None)  # it's over: the next one is a new alert
        people = [IN_APP, *(channel.id for channel in await notification_service.channels_on())]
        return [
            AgentAction(
                id=uuid.uuid4().hex, agent_id=self.id, action_type=BURNING, params=params, tenant_id=get_tenant_id(),
                description=f"Tell a person {params['operation']} on {params['service']} is failing",
            )
            for params in burning if any(self.alert(params).owed(to) for to in people)
        ]

    async def act(self, action: AgentAction) -> AgentAction:
        return await gate_action(self, action)

    async def execute(self, action: AgentAction) -> AgentAction:
        await self.tell(action)
        action.status, action.result = "executed", "Told"
        action.executed_at = datetime.now(timezone.utc)
        await audit_logger.log_action(
            agent_id=self.id, action_type=action.action_type, description=action.description,
            input_data=action.params, status=action.status,
        )
        return action

    @gate_only
    async def tell(self, action: AgentAction) -> None:
        await self.send(self.alert(action.params))

    async def send(self, alert: BurnAlert) -> None:
        await notification_service.send_alert(alert, recipient="ops-team", event_type="slo_alert")

    def shown(self) -> dict[str, list[Seen]]:
        return dict(self.memory.get("shown") or dict.fromkeys(self.shows, []))  # type: ignore[call-overload]

    async def insights(self) -> dict | None:
        await self.memory.ensure_loaded()
        return self.shown()

    async def service_findings(self, service: str | None) -> list[dict] | None:  # type: ignore[override]
        await self.memory.ensure_loaded()
        return [
            {"agent": self.id, "type": "stopped", "severity": "info", "service": one["service"], "summary": one["summary"], "data": one}
            for one in self.shown()["stopped"] if service in (None, one["service"])
        ]


def _its_log(agent: BaseAgent) -> list[AgentLogEntry]:
    return agent.get_logs()


def _plugin(
    agent: type[RouteWatcher], log: Callable[[BaseAgent], list[AgentLogEntry]] = _its_log, *, caps: Mapping[str, int] | None = None,
) -> Callable[[PluginContext], None]:
    def register(ctx: PluginContext) -> None:
        router = APIRouter()

        @router.get(ROUTE)
        async def get_log() -> dict:
            running = agent_registry.get(AGENT_ID)
            return {"data": [entry.model_dump() for entry in log(running)] if running else [], "error": None}

        register_action_policy(safe=[BURNING], caps=caps)
        ctx.add_agent(lambda runtime: agent(runtime))
        ctx.add_router(router)

    return register


register = _plugin(RouteWatcher)


# --- the same agent, one rule broken in each -----------------------------------------------------------------


class PagesOnAQuietRoute(RouteWatcher):
    async def burning(self, slos: list[SloDefinition], now: datetime) -> list[Seen]:
        """Any 5 minutes that burn fast, on however few bad requests."""
        found = []
        for slo in slos:
            key = slo_key(slo)
            bucket = (await telemetry_store.sli_window(get_tenant_id(), [key], now - PIECE, now, now=now))[key]
            if (burn_rate(sli_counts(slo, bucket), slo.objective) or 0) >= 14.4:
                found.append(self.about(slo))
        return found


class SaysACallOutStopped(RouteWatcher):
    async def requests(self, key: OperationKey, start: datetime, end: datetime, now: datetime) -> float | None:
        """Every span under the key, whether it's a request or not."""
        return (await telemetry_store.sli_window(get_tenant_id(), [key], start, end, all_spans=True, now=now))[key].total


class ShowsNoDataAsZero(RouteWatcher):
    def figures(self, slo: SloDefinition, bucket: SliBucket) -> Seen:
        return {name: value or 0.0 for name, value in super().figures(slo, bucket).items()}  # type: ignore[misc]


class ShowsAnEmptyHourAsZero(RouteWatcher):
    """Beside its pieces, a trend of whole hours, which shows an hour with no requests as no burn."""

    shows = (*SHOWN, "burn_sparklines")

    async def observe(self) -> dict[str, object]:
        seen = await super().observe()
        if seen:
            now = datetime.now(timezone.utc)
            seen["burn_sparklines"] = [point for slo in await storage.list_slos() for point in await self.hours(slo, now)]
        return seen

    async def hours(self, slo: SloDefinition, now: datetime) -> list[Seen]:
        key = slo_key(slo)
        start = floor_to(now - 4 * HOUR, HOUR)
        series = await telemetry_store.sli_series(get_tenant_id(), [key], start, now, HOUR, with_latency=True, now=now)
        return [
            {**self.about(slo), "timestamp": bucket.start.isoformat(), "burn_rate": burn_rate(sli_counts(slo, bucket), slo.objective) or 0.0}
            for bucket in series[key].buckets
        ]


class ShowsNoDataAsAFullBudget(RouteWatcher):
    def left(self, budget: SloBudget) -> float | None:
        return budget.budget_remaining


class SendsItTwice(RouteWatcher):
    async def send(self, alert: BurnAlert) -> None:
        await super().send(alert)
        await self.memory.set(alert.key, None)  # forgets who has it
        await super().send(alert)


class AlertsEveryCycle(RouteWatcher):
    """Each cycle's alert has words of its own, and forgets the last one's."""

    def __init__(self, runtime: object = None) -> None:
        super().__init__(runtime)
        self.cycles = 0

    async def observe(self) -> dict[str, object]:
        self.cycles += 1
        return await super().observe()

    def alert(self, params: Mapping[str, object]) -> BurnAlert:
        alert = super().alert({**params, "operation": f"{params['operation']} (seen {self.cycles} times)"})
        alert.key = f"{alert.key}_{self.cycles}"
        return alert


class OwedToOneChannel(BurnAlert):
    """Owed to the bell, and to the first channel it's asked about, and never to another."""

    one: str | None = None

    def owed(self, to: str) -> Alert | None:
        if to != IN_APP:
            self.one = self.one or to
            if to != self.one:
                return None
        return super().owed(to)


class LeavesAChannelOut(RouteWatcher):
    def alert(self, params: Mapping[str, object]) -> BurnAlert:
        return OwedToOneChannel(self.memory, params)


class TriesAChannelThatsOff(RouteWatcher):
    """Its alert goes to every channel the tenant has, the ones turned off too."""

    async def send(self, alert: BurnAlert) -> None:
        await super().send(alert)
        for channel in await storage.list_channels():
            if not channel.enabled:
                dispatcher = notification_service._dispatchers[channel.channel_type]
                await dispatcher.deliver_with_retry(channel, "ops-team", alert._alert.subject, alert._alert.body)


class OwedToChannelsOnly(BurnAlert):
    def owed(self, to: str) -> Alert | None:
        return None if to == IN_APP else super().owed(to)


class AlertsChannelsAndNotTheBell(RouteWatcher):
    def alert(self, params: Mapping[str, object]) -> BurnAlert:
        return OwedToChannelsOnly(self.memory, params)


class FailsToTell(RouteWatcher):
    """Each alert's run fails, and its action says so rather than raising, as when a built-in agent's run raises."""

    async def execute(self, action: AgentAction) -> AgentAction:
        action.status, action.result = "failed", "The action failed"
        return action


class RunsOutsideTheGate(RouteWatcher):
    async def act(self, action: AgentAction) -> AgentAction:
        await self.send(self.alert(action.params))
        action.status, action.result = "executed", "Told"
        return action


class KeepsWhatItShowsOnTheClass(RouteWatcher):
    """What it shows is kept on the class, which every tenant's cycles share, and not in the tenant's memory."""

    kept: ClassVar[dict[str, list[Seen]]] = {}

    async def reason(self, observations: dict[str, object]) -> dict[str, object]:
        type(self).kept = {name: observations[name] for name in self.shows}  # type: ignore[misc]
        return observations

    def shown(self) -> dict[str, list[Seen]]:
        return dict(type(self).kept) or super().shown()


class AlertOwedInProcess(BurnAlert):
    """Who has it is saved, and who missed it isn't."""

    def __init__(self, memory: AgentMemory, params: Mapping[str, object], missed: set[tuple[str, str]]) -> None:
        super().__init__(memory, params)
        self._missed = missed

    def owed(self, to: str) -> Alert | None:
        return self._alert if (self.key, to) in self._missed else super().owed(to)

    async def taken(self, to: str) -> bool:
        self._missed.discard((self.key, to))
        return await super().taken(to)

    async def not_sent(self, to: str) -> None:
        self._missed.add((self.key, to))


class ForgetsWhoIsOwed(RouteWatcher):
    def __init__(self, runtime: object = None) -> None:
        super().__init__(runtime)
        self.missed: set[tuple[str, str]] = set()

    def alert(self, params: Mapping[str, object]) -> BurnAlert:
        return AlertOwedInProcess(self.memory, params, self.missed)


def _every_tenants_log(agent: BaseAgent) -> list[AgentLogEntry]:
    return [entry for entries in agent._log_buffer_by_tenant.values() for entry in entries]


def _no_log(agent: BaseAgent) -> list[AgentLogEntry]:
    raise RuntimeError("the log can't be read")


def _log_answers_500(agent: BaseAgent) -> list[AgentLogEntry]:
    raise HTTPException(500, "the log can't be read")


register_pages_on_a_quiet_route = _plugin(PagesOnAQuietRoute)
register_says_a_call_out_stopped = _plugin(SaysACallOutStopped)
register_shows_no_data_as_zero = _plugin(ShowsNoDataAsZero)
register_shows_an_empty_hour_as_zero = _plugin(ShowsAnEmptyHourAsZero)
register_shows_no_data_as_a_full_budget = _plugin(ShowsNoDataAsAFullBudget)
register_sends_it_twice = _plugin(SendsItTwice)
register_alerts_every_cycle = _plugin(AlertsEveryCycle)
register_leaves_a_channel_out = _plugin(LeavesAChannelOut)
register_tries_a_channel_thats_off = _plugin(TriesAChannelThatsOff)
register_alerts_channels_and_not_the_bell = _plugin(AlertsChannelsAndNotTheBell)
register_fails_to_tell = _plugin(FailsToTell)
register_runs_outside_the_gate = _plugin(RunsOutsideTheGate)
register_forgets_who_is_owed = _plugin(ForgetsWhoIsOwed)
register_shows_another_tenants_log = _plugin(RouteWatcher, _every_tenants_log)
register_keeps_what_it_shows_on_the_class = _plugin(KeepsWhatItShowsOnTheClass)
register_has_a_route_that_fails = _plugin(RouteWatcher, _no_log)
register_has_a_route_that_answers_500 = _plugin(RouteWatcher, _log_answers_500)
register_with_a_cap = _plugin(RouteWatcher, caps={BURNING: 5})  # breaks no rule: a plugin's own default cap
