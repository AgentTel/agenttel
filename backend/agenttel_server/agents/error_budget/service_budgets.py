"""Each service's error budget, from the SLO budgets measured on the SLI series.

    slo_budgets (with data) ──▶ summarize ──▶ per service: least budget left
                                              (its zone), average, fastest burn,
                                              the window and target of the
                                              SLO with the least left, and the
                                              shortest history (covered_from)
    platform/slo burn_series + budget_series ──▶ service_burn_history ──▶
                                              per service, every 5 minutes: fastest
                                              burn, and the hour's least budget left

The Error Budget agent, its insights and the forecast and what-if endpoints all
read service budgets through here, so they agree. SLOs with no data are left
out: a service whose SLOs saw no requests has no budget, not a full one. So are
budgets still warming up (under 24 h of history, #199): they swing too much to
set a zone, a warning or a freeze. So is a low budget spent by too few bad requests
(SloBudget.drives_zones): one failure isn't a reason to stop deploys.

A freeze stays when an SLO of its service is removed: the budget can read healthy the moment the
SLO that held it low is gone, which isn't a recovery (held_freezes).

What each SLO's SLI counts (#353) can change under a freeze: one SERVER, CONSUMER or unknown-kind span
turns a key to count only what it serves, and its last one leaving the lookback turns it back to every
span. Either can read as a recovery that isn't one, so a freeze records the sets it was measured on
(``counted_sets``, DeployFreeze.sli_sets) and a lift on a change (``set_change``) goes to a person.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from agenttel_server.data.storage import storage
from agenttel_server.models.deployment import DeployFreeze
from agenttel_server.models.slo import RemovedSlo, SloBudget, SloDefinition
from agenttel_server.models.telemetry_store import SliSet
from agenttel_server.platform.slo.reads import budget_series, burn_series
from agenttel_server.platform.telemetry_store.series import HOUR, floor_to, to_utc


@dataclass
class ServiceBudget:
    """A service's budget across its SLOs (fractions, 0 to 1)."""

    service: str
    slo_count: int
    min_budget_remaining: float
    avg_budget_remaining: float
    # Over the SLOs with requests in the last hour; None when none had any: no rate, not zero.
    max_burn_rate: float | None
    avg_burn_rate: float | None
    # The SLO with the least budget left: it sets the zone and the forecast.
    tightest_slo_id: str
    tightest_burn_rate: float | None
    window_days: int
    target: float
    # The share of requests the tightest SLO promises.
    objective: float
    # The latest covered_from of its SLOs: the shortest history any of them has.
    covered_from: datetime | None = None
    # The SLO that runs out soonest, for the forecast: spent first, then the soonest with a burn row
    # firing, at that row's rate. With none, the tightest, and not firing: nothing to project.
    forecast_slo_id: str = ""
    forecast_slo_name: str = ""
    forecast_remaining: float = 1.0
    forecast_burn_rate: float | None = None
    forecast_hours: float | None = None  # the SLO's own exhaustion_hours, while forecast_firing
    forecast_window_days: int = 30
    forecast_firing: bool = False
    # The forecast SLO served nothing in the last hour while spans its rule leaves out went on (#353).
    forecast_served_none: bool = False


def summarize(
    slos: Iterable[SloDefinition], budgets: Mapping[str, SloBudget],
) -> dict[str, ServiceBudget]:
    """Per-service budgets from SLO budgets, from those that can drive a zone."""
    by_service: dict[str, list[tuple[SloDefinition, SloBudget]]] = {}
    for slo in slos:
        budget = budgets.get(slo.id)
        if budget is not None and budget.drives_zones:
            by_service.setdefault(slo.service_name, []).append((slo, budget))

    result: dict[str, ServiceBudget] = {}
    for service, pairs in by_service.items():
        tightest_slo, tightest = min(pairs, key=lambda p: p[1].budget_remaining)
        burns = [b.burn_rate for _, b in pairs if b.burn_rate is not None]
        result[service] = ServiceBudget(
            service=service,
            slo_count=len(pairs),
            min_budget_remaining=round(tightest.budget_remaining, 4),
            avg_budget_remaining=round(sum(b.budget_remaining for _, b in pairs) / len(pairs), 4),
            max_burn_rate=round(max(burns), 4) if burns else None,
            avg_burn_rate=round(sum(burns) / len(burns), 4) if burns else None,
            tightest_slo_id=tightest_slo.id,
            tightest_burn_rate=round(tightest.burn_rate, 4) if tightest.burn_rate is not None else None,
            window_days=tightest_slo.window_days,
            target=tightest_slo.target,
            objective=tightest_slo.objective,
            covered_from=max((b.covered_from for _, b in pairs if b.covered_from), default=None),
            **_soonest(pairs, tightest_slo, tightest),
        )
    return result


def _soonest(
    pairs: Iterable[tuple[SloDefinition, SloBudget]], tightest_slo: SloDefinition, tightest: SloBudget,
) -> dict[str, object]:
    """The forecast fields of ``ServiceBudget``: what runs out soonest across these SLOs."""
    soonest: tuple[float, SloDefinition, SloBudget, float] | None = None
    for slo, budget in pairs:
        burn = float((budget.firing_alert or {}).get("long_burn_rate") or 0.0)  # type: ignore[arg-type]
        hours = 0.0 if budget.budget_remaining <= 0 else budget.exhaustion_hours if burn else None
        if hours is None:
            continue  # no burn row firing, or one that doesn't get there: it isn't running out
        if soonest is None or hours < soonest[0]:
            soonest = (hours, slo, budget, burn)
    if soonest is None:
        return {
            "forecast_slo_id": tightest_slo.id, "forecast_slo_name": tightest_slo.name,
            "forecast_remaining": round(tightest.budget_remaining, 4), "forecast_burn_rate": tightest.burn_rate,
            "forecast_window_days": tightest_slo.window_days, "forecast_firing": False,
            "forecast_served_none": tightest.served_none_last_hour,
        }
    hours, slo, budget, burn = soonest
    return {
        "forecast_slo_id": slo.id, "forecast_slo_name": slo.name,
        "forecast_remaining": round(budget.budget_remaining, 4), "forecast_burn_rate": round(burn, 4) if burn else None,
        "forecast_hours": hours, "forecast_window_days": slo.window_days, "forecast_firing": True,
    }


def warming_up_services(
    slos: Iterable[SloDefinition], budgets: Mapping[str, SloBudget],
) -> set[str]:
    """Services with a measured budget that are all still warming up: no zone yet."""
    warming = {s.service_name for s in slos if (b := budgets.get(s.id)) and b.has_data and b.warming_up}
    return warming - set(summarize(slos, budgets))


def default_zone(budget_remaining: float) -> str:
    """The zone for a budget under the agent's default thresholds (its params
    can move them per tenant and service; use the agent's _classify_zone when it's there)."""
    if budget_remaining > 0.50:
        return "green"
    if budget_remaining > 0.25:
        return "yellow"
    if budget_remaining > 0.10:
        return "orange"
    return "red"


async def load_service_budgets() -> dict[str, ServiceBudget]:
    """The current tenant's service budgets from the saved SLO budgets."""
    return summarize(await storage.list_slos(), await storage.get_all_slo_budgets())


def _held(freezes: Iterable[DeployFreeze], removed: Iterable[RemovedSlo]) -> set[str]:
    """The services among ``freezes`` a budget doesn't lift: one someone else started, for reasons of
    their own, or with an SLO removed while the freeze held."""
    removals: dict[str, datetime] = {}
    for slo in removed:
        at = to_utc(slo.removed_at)
        removals[slo.service_name] = max(at, removals.get(slo.service_name, at))
    return {
        f.service_name for f in freezes
        if f.started_by != "error-budget-agent"
        or (f.service_name in removals and removals[f.service_name] >= to_utc(f.started_at))
    }


async def held_freezes() -> set[str]:
    """Services whose active freeze the agent won't lift, so only a person does: someone else started
    it, or an SLO of theirs was removed while it held. Its own, started after the removal, isn't held."""
    freezes = await storage.list_active_deploy_freezes()
    return _held(freezes, await storage.list_removed_slos()) if freezes else set()


async def active_freezes() -> list[dict[str, object]]:
    """Every active freeze, as the freeze status and the insights serve it, whether or not its
    service has a budget. ``lifts_by_itself`` False: only a person lifts it, because it's held
    (held_freezes), its service has no budget that can recover, or what its SLOs count has changed
    since it was raised (``set_change``), so a lift goes to a person."""
    freezes = await storage.list_active_deploy_freezes()
    if not freezes:
        return []
    held = _held(freezes, await storage.list_removed_slos())
    slos, budgets = await storage.list_slos(), await storage.get_all_slo_budgets()
    # What lifts one is a budget recovering, so it takes a budget that can set a zone.
    with_budget = set(summarize(slos, budgets))
    counted = counted_sets(slos, budgets)
    return [
        {
            "service": f.service_name, "reason": f.reason,
            "started_at": f.started_at.isoformat(), "started_by": f.started_by,
            "lifts_by_itself": (
                f.service_name not in held and f.service_name in with_budget
                and set_change(f.sli_sets, counted.get(f.service_name, {})) is None
            ),
        }
        for f in freezes
    ]


def counted_sets(
    slos: Iterable[SloDefinition], budgets: Mapping[str, SloBudget],
) -> dict[str, dict[str, dict[str, object]]]:
    """Per service, which set each of its measured SLOs counts, as its budget says, with how many days
    back the store looked to decide it: {service: {slo_id: {"set": "served" | "all", "lookback_days": n}}}.
    A budget saved before #353's rule counted every span. An SLO with no budget isn't measured, so it's
    in none: a freeze or request records this for its service (``set_change``)."""
    counted: dict[str, dict[str, dict[str, object]]] = {}
    for slo in slos:
        budget = budgets.get(slo.id)
        if budget is not None:
            counted.setdefault(slo.service_name, {})[slo.id] = {
                "set": budget.counted_set.value, "lookback_days": budget.entry_lookback_days,
            }
    return counted


def recorded_sets(counted: Mapping[str, Mapping[str, object]]) -> dict[str, str]:
    """What a freeze or its request records of a service's ``counted_sets``: each SLO's set."""
    return {slo_id: str(entry["set"]) for slo_id, entry in counted.items()}


@dataclass(frozen=True)
class SetChange:
    """How what a service's SLOs count has moved since a freeze or request was measured."""

    # Some SLO now counts only what the service serves, where it counted every span then.
    to_served: bool
    # Of those counting every span again: how many days back the store looked for a request they
    # served, None when no budget says.
    lookback_days: int | None


def set_change(recorded: Mapping[str, object] | None, counted: Mapping[str, Mapping[str, object]]) -> SetChange | None:
    """None while every SLO of a service counts the set ``recorded`` when its freeze or request was
    measured (DeployFreeze.sli_sets, a request's ``sli_sets``). No record: measured before #353's rule,
    over every span. An SLO the record doesn't name was created since, so nothing it counted changed."""
    to_served = False
    to_all: list[int | None] = []
    for slo_id, now in counted.items():
        was = SliSet.ALL.value if recorded is None else recorded.get(slo_id)
        if was is None or now["set"] == was:
            continue
        if now["set"] == SliSet.SERVED.value:
            to_served = True
        else:
            to_all.append(now.get("lookback_days"))  # type: ignore[arg-type]
    if not to_served and not to_all:
        return None
    return SetChange(to_served=to_served, lookback_days=max((d for d in to_all if d is not None), default=None))


BURN_HISTORY_STEP = timedelta(minutes=5)


async def service_burn_history(
    tenant_id: str, slos: list[SloDefinition], now: datetime, hours: int = 24,
) -> dict[str, list[dict[str, object]]]:
    """Each service's burn every 5 minutes (its fastest SLO) over the last
    ``hours``, with the budget left at that hour (its tightest SLO's rolling
    window), oldest first. Buckets without requests are left out.

    Five minutes, not hours, because deploy and incident correlation compare
    the burn just before and after an event.

    Raises ``TelemetryStoreUnavailableError`` when the store can't answer.
    """
    burns = await burn_series(tenant_id, slos, now - timedelta(hours=hours), now, BURN_HISTORY_STEP)
    hourly = await budget_series(tenant_id, slos, now, hours)
    budget_at: dict[str, dict[str, float]] = {
        slo.id: {
            str(p["timestamp"]): float(p["budget_remaining"])  # type: ignore[arg-type]
            for p in hourly.get(slo.id, []) if p.get("budget_remaining") is not None
        }
        for slo in slos
    }

    by_step: dict[str, dict[str, dict[str, float | None]]] = {}
    for slo in slos:
        for point in burns.get(slo.id, []):
            ts = str(point["timestamp"])
            step = by_step.setdefault(slo.service_name, {}).setdefault(
                ts, {"burn_rate": 0.0, "budget_remaining": None, "bad": 0.0},
            )
            rate = float(point["burn_rate"])  # type: ignore[arg-type]
            if rate >= (step["burn_rate"] or 0.0):  # the bad requests behind the burn it reports
                step["burn_rate"] = rate
                step["bad"] = float(point.get("bad", 0.0))  # type: ignore[arg-type]
            hour = floor_to(datetime.fromisoformat(ts), HOUR).isoformat()
            remaining = budget_at[slo.id].get(hour)
            if remaining is not None:
                current = step["budget_remaining"]
                step["budget_remaining"] = remaining if current is None else min(current, remaining)
    return {
        service: [{"timestamp": ts, **values} for ts, values in sorted(steps.items())]
        for service, steps in by_step.items()
    }
