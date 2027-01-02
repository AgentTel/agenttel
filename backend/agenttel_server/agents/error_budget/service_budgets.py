"""Each service's error budget, from the SLO budgets measured on the SLI series.

    slo_budgets (with data) ──▶ summarize ──▶ per service: least budget left
                                              (its zone), average, fastest burn,
                                              the window and target of the
                                              SLO with the least left, the span
                                              its budget covers (budget_span), and
                                              the shortest history (covered_from)
    platform/slo burn_series + budget_series ──▶ burn_histories (one read) ──▶
                                              per service, every 5 minutes: fastest
                                              burn, and the hour's least budget left
                                              (service_burn_history); and each SLO's
                                              own burn and budget, by service

The Error Budget agent, its insights and the forecast and what-if endpoints all
read service budgets through here, so they agree. SLOs with no data are left
out: a service whose SLOs saw no requests has no budget, not a full one. So are
budgets still warming up (under 24 h of history): they swing too much to
set a zone, a warning or a freeze. So is a low budget spent by too few bad requests
(SloBudget.drives_zones): one failure isn't a reason to stop deploys.

Burn alerts don't wait for the 24 hours, though, so a budget still warming up holds its service's deploys
while a critical one fires on it, or once it's spent (warming_up_holds). That is the answer to "Can I
deploy?" alone, the same in Ask Agent, the insights and the check_deploy_safety tool: it sets no zone, and
the agent warns of nothing and asks for no freeze over it. A freeze, then a red zone of the service's own,
still come first.

A freeze stays when an SLO of its service is removed: the budget can read healthy the moment the
SLO that held it low is gone, which isn't a recovery (held_freezes).

A freeze names the SLO with the least budget left when it's decided, and the lift the agent makes by
itself names that same SLO (freeze_slo), whichever SLO has the least left by the time it lifts, as does a
person's lift by hand once it lifts. The lift by itself names that freeze too, the one it read deciding, in
the same read that found it isn't held (liftable_freezes), and lifts it only while it's the one on, or nothing
("Nothing lifted: the freeze on checkout had already ended."), never a freeze that began after that read. A
request to lift or override a freeze is about the freeze on its service as it's asked, and names the SLO that freeze named, both read once, together, as it's asked
(asks_about, asked_freeze): a person's override, a lift a person asks for through a tool, and the ask the
agent puts to a person instead of lifting, once what an SLO counts changed or it stopped serving
(lift_deploy_freeze, below), whose params name the freeze it read deciding to ask, so it reads only that
freeze's SLO. Its request keeps them beside its params (ApprovalRequest.ask_slo_id, ask_freeze_id), so the
row saying it was asked, the person's approval or rejection and its run all name that SLO, whatever the run
did, and so does its close, and nothing reads it again. Approved, it lifts that freeze, in one step that
only lifts it while it's on, or nothing: one that ended, or was replaced by a freeze that began since, isn't
what was approved ("Nothing lifted: the freeze on checkout had already ended."), and while it waits, the
agent closes it once its freeze ends ("freeze already ended").

A person's override or lift through a tool reads the freeze on its service once, before policy, so every
policy gives the same answer (nothing_to_lift). With no freeze on, or a read of the freeze that fails, it
asks nobody and runs nothing, whatever its policy: no request, no notice, no row saying it would have, and
its one row is the one its run would write lifting nothing, naming no SLO: "checkout wasn't frozen"
(NOT_FROZEN), or, its read failing, "The action failed". With a freeze on, its request keeps that same read's freeze and SLO, not read again,
and so does the row of one its policy only records or refuses. So a request that keeps no freeze is one saved
before requests kept it: it lifts whichever freeze is on by then, as before. One that keeps no SLO, its
freeze having named none or the read of the freeze's row having failed, has its run read the SLO the freeze
it lifted named once it lifts (lifted_freeze_slo), and the approval names that. When a read of a freeze's row
fails it names none and the failure is logged: the ask or the lift goes ahead all the same. The agent's own
ask that its policy only records or refuses asks nobody either: its row names its freeze's SLO, read as it's
written through the same code its request's is (ask_slo: BaseAgent.record_only, the agent's refusal), so
it's listed on that SLO's drill-down where the request's rows would be; a freeze that named none, none, and
it's listed on every SLO's of the service.

What each SLO's SLI counts can change under a freeze: one SERVER, CONSUMER or unknown-kind span
turns a key to count only what it serves, and its last one leaving the lookback turns it back to every
span. Either can read as a recovery that isn't one, so a freeze records the sets of the SLOs that set
its zone when it was measured (``counted_sets``, ``recorded_sets``, DeployFreeze.sli_sets) and a lift on
a change in one of those, where the set decides what it reads now (``set_change``), goes to a person. So
does a lift once one of those stopped serving: it reads no data and leaves the zone, while the calls out
under its name, which every span would count, go on.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta

from agenttel_server.data.storage import storage
from agenttel_server.models.approval import (
    ApprovalRequest,
    ApprovalStatus,
    AskedAbout,
    ExecutionOutcome,
)
from agenttel_server.models.audit import AuditQuery
from agenttel_server.models.capabilities import ACTION_FAILED_MESSAGE
from agenttel_server.models.deployment import DeployFreeze
from agenttel_server.models.slo import RemovedSlo, SloBudget, SloDefinition
from agenttel_server.models.telemetry_store import SliSet
from agenttel_server.platform.slo.reads import budget_series, burn_series
from agenttel_server.platform.slo.windows import (
    Counts,
    coverage_span,
    hours_to_serve,
    requests_to_recover,
)
from agenttel_server.platform.slo.zones import DEFAULT_LINES
from agenttel_server.platform.telemetry_store.series import HOUR, floor_to, to_utc

logger = logging.getLogger(__name__)

# What a lift or an override says when no freeze is on its service to lift: its run's row and result, an approval's
# result, a tool's error and the override API's answer, and a person's override or lift through a tool refused
# before policy (nothing_to_lift).
NOT_FROZEN = "{service} wasn't frozen"
# The requests to lift a freeze: the agent's own ask (lift_deploy_freeze naming its freeze in its params), a lift a
# person asks for through a tool (the same type, naming none there) and a person's override.
LIFT_REQUEST_TYPES = ("lift_deploy_freeze", "override_deployment_freeze")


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
    # The SLO with the least budget left: it sets the zone and the forecast, and its burn is what a freeze
    # quotes. Two with the same least left: the one made first (summarize).
    tightest_slo_id: str
    tightest_burn_rate: float | None
    window_days: int
    target: float
    # The share of requests the tightest SLO promises.
    objective: float
    # The latest covered_from of its SLOs: the shortest history any of them has.
    covered_from: datetime | None = None
    # How much of its window the tightest SLO's budget covers, the figure min_budget_remaining is, when that's
    # less than the window, as the SLO page writes it ("1.1 of 30 days"): its messages say "17.7% left (measured
    # over 1.1 of 30 days)". None over the whole window.
    budget_span: str | None = None
    # The SLO that runs out soonest, for the forecast: spent first, then the soonest with a burn row
    # firing, at that row's rate. With none, the tightest, and not firing: nothing to project.
    forecast_slo_id: str = ""
    forecast_slo_name: str = ""
    forecast_remaining: float = 1.0
    forecast_burn_rate: float | None = None
    forecast_hours: float | None = None  # the SLO's own exhaustion_hours, while forecast_firing
    forecast_window_days: int = 30
    forecast_firing: bool = False
    # The forecast SLO served nothing in the last hour while spans its rule leaves out went on.
    forecast_served_none: bool = False


def summarize(
    slos: Iterable[SloDefinition], budgets: Mapping[str, SloBudget],
) -> dict[str, ServiceBudget]:
    """Per-service budgets from SLO budgets, from those that can drive a zone. When two SLOs of a service
    tie for the least budget left, the tightest is the first of them in ``slos``: the one made first, as
    the store lists SLOs oldest first, so the SLO a freeze or warning names doesn't change from run to run."""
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
            # Over the tightest SLO's own history, measured up to when its budget was
            budget_span=coverage_span(tightest.covered_from, tightest_slo.window_days, tightest.computed_at),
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


@dataclass(frozen=True)
class WarmingUpHold:
    """An SLO still warming up that holds its service's deploys (warming_up_holds), with what its reason
    says (handlers.freeze_budget reads ``params``)."""

    service: str
    slo_id: str
    budget_remaining: float
    # The last hour's burn; None with no requests in it
    burn_rate: float | None
    # How much of its window its budget covers, as ServiceBudget.budget_span: "40 minutes of 30 days"
    budget_span: str | None
    # A spent budget with no alert firing, else None: when its last alert cleared, if one has fired; how many
    # more good requests bring it back above 0%; and in how long at its rate so far, when it had requests in
    # the last hour and that's within its first day. After it, the budget goes by its zone, and 1% left is red.
    alert_cleared_at: datetime | None = None
    requests_to_recover: int | None = None
    hours_to_recover: float | None = None
    # A latency SLO's threshold, which its good requests are under
    threshold_ms: float | None = None

    @property
    def params(self) -> dict[str, object]:
        """The budget as a decision's params give it, for freeze_budget's sentence ("Its budget is down to
        0% left (measured over 40 minutes of 30 days), burning at 158× over the last hour.")."""
        return {
            "budget_remaining": self.budget_remaining, "burn_rate": self.burn_rate, "budget_span": self.budget_span,
        }


def holds_deploys(budget: SloBudget) -> bool:
    """Whether a budget still warming up holds its service's deploys: it has data, isn't spent by too few
    bad requests (``low_traffic``), and a critical burn alert fires on it or it's spent, with an alert firing
    or not: an outage in the first minutes holds deploys until enough good requests follow, as a spent budget
    does after the first day. One past its first day goes by its zone instead, and one with no data never holds."""
    if not (budget.has_data and budget.warming_up) or budget.low_traffic:
        return False
    return (budget.firing_alert or {}).get("severity") == "critical" or budget.budget_remaining <= 0


def _recovery(slo: SloDefinition, budget: SloBudget) -> dict[str, object]:
    """WarmingUpHold's recovery fields, for a spent budget with no alert firing; {} for any other."""
    if budget.budget_remaining > 0 or budget.firing_alert:
        return {}
    found: dict[str, object] = {"alert_cleared_at": budget.alert_cleared_at}
    if budget.bad is None or budget.total is None:
        return found
    counts = Counts(total=budget.total, bad=budget.bad)
    requests = requests_to_recover(counts, slo.objective)
    if requests is None:
        return found
    # A budget a hair over 0% is saved as 0%, and one more good request is still needed
    found["requests_to_recover"] = requests = max(1, requests)
    if budget.burn_rate is None or budget.covered_from is None:
        return found
    measured = to_utc(budget.computed_at)
    hours = hours_to_serve(requests, counts, measured - to_utc(budget.covered_from))
    until = budget.warming_up_until
    if hours is not None and (until is None or hours <= (to_utc(until) - measured) / timedelta(hours=1)):
        found["hours_to_recover"] = round(hours, 4)
    return found


def warming_up_holds(
    slos: Iterable[SloDefinition], budgets: Mapping[str, SloBudget],
) -> dict[str, WarmingUpHold]:
    """For each service, the SLO still warming up that holds its deploys (holds_deploys). With several, the
    one with the least budget left, then the fastest burn, then the one made first (the store lists SLOs
    oldest first). Which answer wins is each reader's: a freeze, then the service's own red zone, come
    before a hold, and a hold before any other zone."""
    held: dict[str, tuple[tuple[float, float, int], SloDefinition, SloBudget]] = {}
    for order, slo in enumerate(slos):
        budget = budgets.get(slo.id)
        if budget is None or not holds_deploys(budget):
            continue
        burn = budget.burn_rate if budget.burn_rate is not None else -math.inf
        key = (budget.budget_remaining, -burn, order)
        if slo.service_name not in held or key < held[slo.service_name][0]:
            held[slo.service_name] = (key, slo, budget)
    return {
        service: WarmingUpHold(
            service=service,
            slo_id=slo.id,
            budget_remaining=round(budget.budget_remaining, 4),
            burn_rate=round(budget.burn_rate, 4) if budget.burn_rate is not None else None,
            budget_span=coverage_span(budget.covered_from, slo.window_days, budget.computed_at),
            threshold_ms=slo.threshold_ms,
            **_recovery(slo, budget),  # type: ignore[arg-type]
        )
        for service, (_, slo, budget) in held.items()
    }


def default_zone(budget_remaining: float) -> str:
    """The zone for a budget under the agent's default lines (its params
    can move them per tenant and service; use the agent's _classify_zone when it's there)."""
    return DEFAULT_LINES.zone(budget_remaining)


def zone_of(agent: object, budget_remaining: float, service: str) -> str:
    """A service's zone as the Error Budget agent ``agent`` classifies it, with its thresholds and any it
    keeps for the service; the default thresholds when no such agent runs here. Its insights and Ask
    Agent read zones through here, so they agree."""
    classify = getattr(agent, "_classify_zone", None)
    return classify(budget_remaining, service=service) if classify else default_zone(budget_remaining)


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


async def liftable_freezes() -> dict[str, DeployFreeze]:
    """The active freezes the agent may lift by itself, by service: each one that isn't held (held_freezes), from
    one read of the freezes on. Its lift, or its ask to a person, is about the freeze this read found
    (ErrorBudgetAgent._lift), never one a second read would find: a person's that replaced it since is held, and
    isn't the agent's to decide on."""
    freezes = await storage.list_active_deploy_freezes()
    if not freezes:
        return {}
    held = _held(freezes, await storage.list_removed_slos())
    return {f.service_name: f for f in freezes if f.service_name not in held}


AGENT_ID = "error-budget-agent"


def ask_stands(request: ApprovalRequest | None) -> bool:
    """Whether the agent's newest ask to lift a freeze stands for that freeze, so it doesn't ask again:
    waiting, rejected, or approved and run. Not one closed (expired), nor one approved that lifted nothing
    (its run failed, as when the budget, read again, was back under the line), nor one approved whose outcome
    is unknown (a lift of a freeze that's over does nothing): once the budget is back over the lift line it's
    asked anew, with the new figure."""
    return request is not None and request.status != ApprovalStatus.EXPIRED and not (
        request.status == ApprovalStatus.APPROVED
        and request.execution_status in (ExecutionOutcome.FAILED, ExecutionOutcome.UNKNOWN)
    )


async def latest_lift_ask(freeze_id: str) -> ApprovalRequest | None:
    """The agent's newest ask to lift this freeze. Only its own asks name a freeze in their params: a lift a
    person asks for through a tool, under the same agent and action type, keeps the freeze it was asked about
    beside them (ApprovalRequest.ask_freeze_id), and isn't the agent asking."""
    return await storage.get_latest_approval_for_freeze(AGENT_ID, "lift_deploy_freeze", freeze_id)


# The agent's freeze, and one a request saved before the tool raised enforce_deployment_freeze.
FREEZE_ACTION_TYPES = ("enforce_deployment_freeze", "enforce_deploy_freeze")


async def freeze_slo(freeze: DeployFreeze) -> str | None:
    """The SLO the agent's freeze named when it was recorded: its params' slo_id, which the row of its
    recording keeps beside the freeze's id (execute_freeze). The lift it makes by itself names it too, and so
    does a person's lift by hand once it lifts (api/error_budget.py, manual_unfreeze, through lifted_freeze_slo
    below). A request to lift or override it reads it once as it's asked (asked_freeze, below) and keeps it
    (ApprovalRequest.ask_slo_id): the row of its ask, of the person's answer and of its run name it from there,
    not read again (platform/approval.py). The run of a request that keeps none reads it once it lifts
    (handlers.py, execute_lift_freeze; actions.py, lift_deploy_freeze; through lifted_freeze_slo), as does a
    lift through a tool run at once. So a freeze and its lift are listed on the same SLO's drill-down whichever
    SLO has the least budget left by then, and a row that names it on no other SLO's. An agent's freeze row
    that ran is written only when a freeze starts, and none starts on a service while one is on, so the active
    freeze's row is the service's newest. None when it named none: recorded before freezes named their SLO,
    carried over from agent memory, or older than the audit log keeps. A freeze asked for through a tool read
    no budget, so it names none either, and it's held: the agent doesn't lift it by itself (held_freezes)."""
    return await _freeze_row_slo(freeze.service_name, freeze.id)


async def _freeze_row_slo(service: str, freeze_id: str) -> str | None:
    """freeze_slo, by the freeze's service and id: the service's newest row of an agent's freeze that ran, if
    it's that freeze's, names its SLO. None when it's another's, as once that freeze was replaced."""
    page = await storage.query_audit_entries(
        AuditQuery(
            agent_id=AGENT_ID, actor_kind="agent", action_types=FREEZE_ACTION_TYPES, service=service,
            outcome="executed",
        ),
        limit=1,
    )
    for entry in page.entries:
        if entry.output_data.get("freeze_id") == freeze_id:
            slo_id = entry.input_data.get("slo_id")
            return slo_id if isinstance(slo_id, str) and slo_id else None
    return None


async def lifted_freeze_slo(freeze: DeployFreeze) -> str | None:
    """freeze_slo for a lift that has lifted ``freeze``: its row names what this gives. The freeze is off by the
    time it reads, so a read that fails names none, and is logged: the lift is still recorded and answered as
    done, listed on each SLO's drill-down of the service as a lift that names none is. Should another freeze
    have started since, the newest row it finds can be that one's, which isn't this freeze's: none then too."""
    try:
        return await freeze_slo(freeze)
    except Exception as e:
        logger.warning("Failed to read the SLO the freeze on %s named: %s", freeze.service_name, e)
        return None


async def asks_about(action_type: str, params: Mapping[str, object]) -> AskedAbout | None:
    """What a request to lift or override a freeze is about, read once, in one read (ErrorBudgetAgent.ask_slo is
    this): a person's override and a lift a person asks for through a tool, the freeze on its service and the SLO
    it named; the agent's own ask to lift, whose params name the freeze it read deciding to ask, that freeze's SLO
    alone (asked_freeze). A person's is read before policy (nothing_to_lift), and the request keeps that read.
    None for every other request: it names what its params name."""
    if action_type not in LIFT_REQUEST_TYPES:
        return None
    named = params.get("freeze_id") if action_type == "lift_deploy_freeze" else None
    return await asked_freeze(str(params.get("service", "")), named if isinstance(named, str) else None)


def nothing_to_lift(asked: AskedAbout, service: str) -> str | None:
    """Why a person's override of the freeze on ``service``, or a lift a person asks for through a tool, asks
    nobody and runs nothing, from the read of the freeze made before policy (asks_about, through
    platform/approval.read_ask), so every policy gives the same answer: the read failed ("The action failed"),
    or no freeze is on ("checkout wasn't frozen"). Its one row is the one its run would write lifting nothing, and
    its answer, the override API's or the tool's, says the same. None while one is on: the request keeps that read's
    freeze and SLO, so its approval acts on that freeze alone, and a row that asks nobody names that SLO."""
    if asked.read_failed:
        return ACTION_FAILED_MESSAGE
    if asked.freeze_id is None:
        return NOT_FROZEN.format(service=service)
    return None


async def asked_freeze(service: str, freeze_id: str | None = None) -> AskedAbout:
    """What a request to lift or override the freeze on ``service`` is about, read once, in one read: the freeze
    then on, and the SLO it named (freeze_slo). The request keeps both (ApprovalRequest.ask_freeze_id,
    ask_slo_id): approved, it lifts that freeze or nothing, and every row of the request names that SLO. The
    agent's own ask names the freeze it read deciding to ask in its params (``freeze_id``): it gets that freeze's
    SLO alone, never another's that began since, and keeps no freeze beside its params. No freeze on: neither;
    one that named no SLO: the freeze alone. A read that fails is logged: of the freeze, neither, and
    ``read_failed``, so a person's ask is refused (nothing_to_lift); of its row, the freeze alone, and the ask goes
    ahead, as it did before it read anything, since a lift or an override is the way through a freeze and that
    read only places its rows."""
    if freeze_id:
        try:
            return AskedAbout(slo_id=await _freeze_row_slo(service, freeze_id))
        except Exception as e:
            logger.warning("Failed to read the SLO the freeze on %s named: %s", service, e)
            return AskedAbout()
    try:
        freeze = await storage.get_active_deploy_freeze(service)
    except Exception as e:
        logger.warning("Failed to read the SLO the freeze on %s named: %s", service, e)
        return AskedAbout(read_failed=True)
    if freeze is None:
        return AskedAbout()
    try:
        slo_id = await freeze_slo(freeze)
    except Exception as e:
        logger.warning("Failed to read the SLO the freeze on %s named: %s", service, e)
        slo_id = None
    return AskedAbout(slo_id=slo_id, freeze_id=freeze.id)


async def active_freezes() -> list[dict[str, object]]:
    """Every active freeze, as the freeze status and the insights serve it, whether or not its
    service has a budget. ``lifts_by_itself`` False: the agent doesn't lift it on its own, because it's
    held (held_freezes), its service has no budget that can recover, or what its SLOs count has changed
    since it was raised (``set_change``). ``asks_before_lifting`` True: the last of those while the agent
    would still ask a person in Decisions, or its ask waits there; not once a person's answer stands for
    the freeze (``ask_stands``), as a rejection does. Otherwise only a person lifts it."""
    freezes = await storage.list_active_deploy_freezes()
    if not freezes:
        return []
    held = _held(freezes, await storage.list_removed_slos())
    slos, budgets = await storage.list_slos(), await storage.get_all_slo_budgets()
    # What lifts one is a budget recovering, so it takes a budget that can set a zone.
    with_budget = set(summarize(slos, budgets))
    counted = counted_sets(slos, budgets)
    listed: list[dict[str, object]] = []
    for f in freezes:
        agents = f.service_name not in held and f.service_name in with_budget
        changed = agents and set_change(f.sli_sets, counted.get(f.service_name, {})) is not None
        asks = changed
        if changed:  # unless a person's answer stands for it: a waiting ask is still the agent asking
            latest = await latest_lift_ask(f.id)
            asks = not ask_stands(latest) or (latest is not None and latest.status == ApprovalStatus.PENDING)
        listed.append({
            "service": f.service_name, "reason": f.reason,
            "started_at": f.started_at.isoformat(), "started_by": f.started_by,
            "lifts_by_itself": agents and not changed, "asks_before_lifting": asks,
        })
    return listed


def counted_sets(
    slos: Iterable[SloDefinition], budgets: Mapping[str, SloBudget],
) -> dict[str, dict[str, dict[str, object]]]:
    """Per service, which set each of its measured SLOs counts, as its budget says, and what that set
    can do to the service's zone: {service: {slo_id: {...}}} with

        set            "served" or "all"; a budget saved before the entry-span rule counted every span
        lookback_days  how many days back the store looked to decide it
        operation      what the SLO is on; None, the whole service
        sets_zone      the budget can set the zone (SloBudget.drives_zones): only such an SLO can
                       have held a freeze, so a freeze or request records only these (``recorded_sets``)
        set_matters    its set decides what it reads: it has data, or reads none only because its rule
                       leaves out the spans in its window (``stopped_serving``). One with no spans in its
                       window reads no data on either set, so a change of set is nothing a lift rests on
        stopped_serving  it reads no data because its rule leaves out the spans in its window: its
                       operation served nothing there while its calls out or inner work went on, so it
                       sets no zone now, though those spans would hold it red over every span

    An SLO with no budget isn't measured, so it's in none."""
    counted: dict[str, dict[str, dict[str, object]]] = {}
    for slo in slos:
        budget = budgets.get(slo.id)
        if budget is not None:
            counted.setdefault(slo.service_name, {})[slo.id] = {
                "set": budget.counted_set.value, "lookback_days": budget.entry_lookback_days,
                "operation": slo.operation_name or None, "sets_zone": budget.drives_zones,
                "set_matters": budget.has_data or budget.status_reason == "stopped_serving",
                "stopped_serving": not budget.has_data and budget.status_reason == "stopped_serving",
            }
    return counted


def recorded_sets(counted: Mapping[str, Mapping[str, object]]) -> dict[str, str]:
    """What a freeze or its request records of a service's ``counted_sets``: the set of each SLO that set
    its zone. One with no data, still warming up or on too few bad requests can't have held it,
    and when it does count, its budget only joins the least one left: it can't be what reads recovered."""
    return {slo_id: str(entry["set"]) for slo_id, entry in counted.items() if entry.get("sets_zone", True)}


@dataclass(frozen=True)
class SetChange:
    """How what a service's SLOs count has moved since a freeze or request was measured: the operations
    whose SLOs moved each way (None: an SLO on the whole service), in name order."""

    # Reading no data now because they stopped serving (``stopped_serving``), whatever set they count:
    # what failed when it froze isn't counted any more, so the service can read recovered on the rest.
    stopped: tuple[str | None, ...] = ()
    # Now counting only what they serve, where they counted every span then.
    to_served: tuple[str | None, ...] = ()
    # Counting every span again.
    to_all: tuple[str | None, ...] = ()
    # Of those counting every span again: how many days back the store looked for a request they
    # served, None when no budget says.
    lookback_days: int | None = None


def set_change(recorded: Mapping[str, object] | None, counted: Mapping[str, Mapping[str, object]]) -> SetChange | None:
    """None while every SLO a lift could rest on counts the set ``recorded`` when its freeze or request
    was measured (DeployFreeze.sli_sets, a request's ``sli_sets``). No record: measured before the
    entry-span rule, over every span, every SLO. An SLO the record doesn't name was created since, or set no zone
    then (``recorded_sets``); one whose set decides nothing it reads now (``set_matters``) can't be what
    reads recovered. Neither counts as a change. One it names that stopped serving does, whatever set it
    counts: it reads no data, so it's out of the zone, while its calls out go on, which every span would
    count, as before the rule. One with no spans in its window at all reads no data either way."""
    stopped: set[str | None] = set()
    served: set[str | None] = set()
    every: set[str | None] = set()
    lookbacks: list[int | None] = []
    for slo_id, now in counted.items():
        was = SliSet.ALL.value if recorded is None else recorded.get(slo_id)
        if was is None:
            continue
        operation = now.get("operation")
        if now.get("stopped_serving"):
            stopped.add(operation)  # type: ignore[arg-type]
            continue
        if now["set"] == was or not now.get("set_matters", True):
            continue
        if now["set"] == SliSet.SERVED.value:
            served.add(operation)  # type: ignore[arg-type]
        else:
            every.add(operation)  # type: ignore[arg-type]
            lookbacks.append(now.get("lookback_days"))  # type: ignore[arg-type]
    if not stopped and not served and not every:
        return None
    return SetChange(
        stopped=_in_name_order(stopped), to_served=_in_name_order(served), to_all=_in_name_order(every),
        lookback_days=max((d for d in lookbacks if d is not None), default=None),
    )


def _in_name_order(operations: set[str | None]) -> tuple[str | None, ...]:
    """The whole service first, then operations by name."""
    return tuple(sorted(operations, key=lambda op: (op is not None, op or "")))


BURN_HISTORY_STEP = timedelta(minutes=5)


@dataclass(frozen=True)
class BurnHistories:
    """Both histories from one read (burn_histories). ``services``: each service's (service_burn_history).
    ``slos``: each SLO's own, by service, then SLO id: its burn and bad requests every 5 minutes, with its own
    budget left at that hour (None when that hour has none), oldest first, the same buckets the service's are
    made of."""

    services: dict[str, list[dict[str, object]]]
    slos: dict[str, dict[str, list[dict[str, object]]]]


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
    return (await burn_histories(tenant_id, slos, now, hours)).services


async def burn_histories(
    tenant_id: str, slos: list[SloDefinition], now: datetime, hours: int = 24,
) -> BurnHistories:
    """Each service's burn history (service_burn_history) and each SLO's own, from one read: the Error Budget
    agent's deploy correlation reads the service's to decide whether a deploy looks like the cause, then its
    SLOs' to name the one whose burn moved.

    Raises ``TelemetryStoreUnavailableError`` when the store can't answer.
    """
    burns = await burn_series(tenant_id, slos, now - timedelta(hours=hours), now, BURN_HISTORY_STEP, now=now)
    hourly = await budget_series(tenant_id, slos, now, hours)
    budget_at: dict[str, dict[str, float]] = {
        slo.id: {
            str(p["timestamp"]): float(p["budget_remaining"])  # type: ignore[arg-type]
            for p in hourly.get(slo.id, []) if p.get("budget_remaining") is not None
        }
        for slo in slos
    }

    by_step: dict[str, dict[str, dict[str, float | None]]] = {}
    own: dict[str, dict[str, list[dict[str, object]]]] = {}
    for slo in slos:
        for point in burns.get(slo.id, []):
            ts = str(point["timestamp"])
            step = by_step.setdefault(slo.service_name, {}).setdefault(
                ts, {"burn_rate": 0.0, "budget_remaining": None, "bad": 0.0},
            )
            rate = float(point["burn_rate"])  # type: ignore[arg-type]
            bad = float(point.get("bad", 0.0))  # type: ignore[arg-type]
            if rate >= (step["burn_rate"] or 0.0):  # the bad requests behind the burn it reports
                step["burn_rate"] = rate
                step["bad"] = bad
            hour = floor_to(datetime.fromisoformat(ts), HOUR).isoformat()
            remaining = budget_at[slo.id].get(hour)
            if remaining is not None:
                current = step["budget_remaining"]
                step["budget_remaining"] = remaining if current is None else min(current, remaining)
            own.setdefault(slo.service_name, {}).setdefault(slo.id, []).append(
                {"timestamp": ts, "burn_rate": rate, "budget_remaining": remaining, "bad": bad},
            )
    return BurnHistories(
        services={
            service: [{"timestamp": ts, **values} for ts, values in sorted(steps.items())]
            for service, steps in by_step.items()
        },
        slos={
            service: {slo_id: sorted(points, key=lambda p: str(p["timestamp"])) for slo_id, points in by_slo.items()}
            for service, by_slo in own.items()
        },
    )
