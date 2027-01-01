"""SLO Agent action handlers — execute_* functions extracted from SloAgent."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Callable, Collection, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from typing import NamedTuple

from ulid import ULID

from agenttel_server.agents.base import WOULD_HAVE_PREFIX
from agenttel_server.agents.coordinator import coordinator
from agenttel_server.agents.memory import AgentMemory
from agenttel_server.agents.slo.alert_delivery import (
    CLEARS_WITHIN,
    ENDS_OUTAGE,
    BurnAlertDelivery,
    BurnClearDelivery,
    Entry,
)
from agenttel_server.agents.slo.baselines import SHIFT_DAYS
from agenttel_server.agents.slo.formatting import format_error_rate, format_p99, format_slo_target
from agenttel_server.agents.slo.history import AlertChange, record_burn_change
from agenttel_server.agents.slo.recheck import apply_update, still_waiting
from agenttel_server.core.audit import audit_logger
from agenttel_server.core.notifications import notification_service
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction
from agenttel_server.models.events import AgentEvent, EventType
from agenttel_server.models.slo import (
    UNREADABLE_STATEMENT,
    ProposalRisk,
    SloDefinition,
    SloProposal,
    SloType,
    format_objective,
    slo_subject,
)
from agenttel_server.platform.alert_events import AlertEvent, page_summary
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.gate_scope import gate_only
from agenttel_server.platform.notifications import Alert, goes_to_channels, inbox_severity
from agenttel_server.platform.slo.burn_events import (
    BURN_EVENT_CLASS,
    LAST_QUIET_AT,
    OPEN_BURN_ALERTS,
    QUIET_SECONDS,
    BurnAlertFired,
    BurnCleared,
    OpenBurnAlerts,
    burn_alert_fired_data,
    burn_cleared_data,
    burn_cleared_stamp,
    clear_decided,
    open_alerts,
    outage_key,
    still_open_since,
)
from agenttel_server.platform.slo.measure import ALERT_WINDOWS, clears_within
from agenttel_server.platform.slo.windows import (
    burn_or_none,
    burn_words,
    format_budget_left,
    format_burn,
    format_clock,
    format_window,
    measured_over,
    measured_over_field,
)
from agenttel_server.ws.events import event_bus

logger = logging.getLogger(__name__)

# How many of the SLOs in one alert its notification names.
ALERT_NAMES_LISTED = 10
# From this many SLOs burning on a service, the alert's title counts them rather than naming the worst.
ALERT_COUNTED_FROM = 3
# What the time an alert will clear by is rounded up to.
_CLOCK_STEP = timedelta(minutes=5)
# How late a clear can be seen by an agent that looks every 30 s (_clears_within in agent.py), for an entry without its time.
_LOOKED_AT_LATE = timedelta(minutes=2)

# The burn-rate alert, in the bell and on every channel: the title says what's burning, the line under it how
# fast, what's left and how bad. An SLO is named as the screens name it, by its operation on its service
# and its type, never by its stored name. {burn} is the burn over the long window of the alert that fired,
# the window the SLO page names its row by ("72 h / 6 h alert"), and {window} that window ("hour", "72
# hours"): a window that fires always has requests. {target} is the SLO's target as the lists show it, " (99%)" or
# " (99% under 250 ms)", so two SLOs on one operation read apart, else nothing (_target). {measured} is the span the
# budget covers when that's less than the SLO's window, " (measured over 1.1 of 30 days)", else nothing (measured_over).
ALERT_TITLE = "{operation} on {service} is burning its {kind} budget{target}"
ALERT_TITLE_SERVICE = "{service} is burning its {kind} budget{target}"
ALERT_TITLE_COUNTED = "{count} SLOs on {service} are burning their budgets"
ALERT_BODY = "Burning at {burn} over the last {window}, with {left} of its budget left{measured}. Severity: {severity}."
# The body naming the SLO its figures are for, as "Also burning" names the others: under a title that counts
# them, and as every alert's line in the activity on Home and on the service page, which has no title.
ALERT_NAMED = (
    "{name} is burning at {burn} over the last {window}, with {left} of its budget left{measured}. Severity: {severity}."
)
ALERT_ALSO = " Also burning: {names}"
# When the alert clears at the latest once nothing burns, {at} a time of day with its zone (_clears_by).
ALERT_CLEARS = " If the burn stops now, it will clear by about {at}."

# The burn-rate alert's resolve message, in the bell and on the channels the alert's rule sends to, once no row of
# its SLO fires (or the SLO was removed): its title and line as the alert's, its severity the highest that
# cleared. {target}, {left} and {measured} as in the alert, {left} and {measured} from the run that cleared it, and
# {at} when that was, a time of day with its zone.
RESOLVED_TITLE = "{operation} on {service} has stopped burning its {kind} budget{target}"
RESOLVED_TITLE_SERVICE = "{service} has stopped burning its {kind} budget{target}"
RESOLVED_TITLE_COUNTED = "{count} SLOs on {service} have stopped burning their budgets"
RESOLVED_BODY = "Its {severity} burn-rate alert cleared at {at}, with {left} of its budget left{measured}."
# Under a title that counts them.
RESOLVED_BODY_NAMED = "The {severity} burn-rate alert on {name} cleared at {at}, with {left} of its budget left{measured}."
RESOLVED_BODY_REMOVED = "{name} was removed, so its {severity} burn-rate alert cleared at {at}."
# After what cleared: what the reader hears next, and nothing more on a removed SLO.
RESOLVED_NEXT = " Another alert will be sent if it burns again."
RESOLVED_NEXT_ANY = " Another alert will be sent if one of them burns again."
RESOLVED_NEXT_REMOVED = " No more alerts will be sent for it."
RESOLVED_NEXT_ALL_REMOVED = " No more alerts will be sent for them."
# The line in the activity, which has no title and its own time.
RESOLVED_NAMED = "{name} has stopped burning, with {left} of its budget left{measured}."
RESOLVED_REMOVED = "{name} was removed, so its {severity} burn-rate alert is closed."
RESOLVED_ALSO = " Also stopped burning: {names}"

# The target recommendation (a tighter target would fit) and the risk warning (the target may not hold), in the
# bell: the title names the SLO as the burn-rate alert's does, and the body opens with the suggested target, the
# promise as the SLO page shows it ("99.7%", "99% under 250 ms"), then the figures behind it over the two weeks the
# agent compares, as the services page shows them. Each is the average of a week's hourly readings (an hour's
# error rate, or its p99), not a figure over the week's requests, and the words say so. An availability warning
# says what its target allows, so one that's still met reads as met. A latency warning past the cap suggests no
# target: its body is the agent's words for that (``past_cap``).
TIGHTER_TITLE = "{operation} on {service} could hold a tighter {kind} target"
TIGHTER_TITLE_SERVICE = "{service} could hold a tighter {kind} target"
AT_RISK_TITLE = "{operation} on {service} may not hold its {kind} target"
AT_RISK_TITLE_SERVICE = "{service} may not hold its {kind} target"
SUGGESTED_BODY = "Suggested target: {new} in place of {old}."
ERRORS_MOVED = (
    "Its hourly error rate {moved} to an average of {current} over the last {days} days, from {previous} the {days} days before."
)
P99_MOVED = "Its hourly p99 {moved} to an average of {current} over the last {days} days, from {previous} the {days} days before."
TARGET_ALLOWS = "Its target allows {allowed}."
# Its line in the activity on Home and on the service page, which has no title: the suggestion and the SLO by name.
SUGGESTED_LINE = "Suggested {new} in place of {old} for {name}."
NONE_SUGGESTED_LINE = "No new target suggested for {name}."


def _format_target(action: AgentAction, key: str) -> str:
    """A target from the action's params in its unit, or as given if it isn't a number."""
    statement = action.params.get(f"{key}_statement")
    if statement:
        return str(statement)
    value = action.params.get(key)
    try:
        return format_slo_target(str(action.params.get("slo_type", "")), float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return str(value)


def _slo_link(action: AgentAction) -> str:
    """Where an SLO notification leads: the SLO's page, else the SLO agent."""
    return _slo_page(action.params.get("slo_id"))


def _slo_page(slo_id: object) -> str:
    return f"/slos/{slo_id}" if slo_id else "/agents/slo-agent"


async def _announce(agent_id: str, event_type: str, data: dict[str, object]) -> None:
    """Announce an action that's done and audited: an event that can't go out doesn't
    change how the action ended (its one audit row already says)."""
    try:
        await event_bus.publish(event_type, data, agent_id=agent_id)
    except Exception:
        logger.warning("Agent %s: failed to publish %s", agent_id, event_type, exc_info=True)


async def _remember(memory: AgentMemory, key: str, item: dict[str, object], max_items: int) -> None:
    """Keep a done and audited action in the agent's list: a list that can't be written
    doesn't change how the action ended either."""
    try:
        await memory.append_to_list(key, item, max_items=max_items)
    except Exception:
        logger.warning("Failed to add to %s in the SLO agent's memory", key, exc_info=True)


async def _remember_active_alerts(memory: AgentMemory, alerts: list[dict[str, object]], max_items: int) -> None:
    """Keep alerts in ``active_alerts``, the newest of each (SLO, severity): one firing for hours
    is one entry and pushes out no other SLO's. Like ``_remember``, a list that can't be written
    doesn't change how the action ended."""

    def key(alert: dict[str, object]) -> tuple[object, object]:
        return alert.get("slo_id"), alert.get("severity")

    fired = {key(alert) for alert in alerts}
    try:
        current = memory.get("active_alerts", []) or []
        kept = [
            alert for alert in (current if isinstance(current, list) else [])
            if not isinstance(alert, dict) or key(alert) not in fired
        ]
        await memory.set("active_alerts", [*kept, *alerts][-max_items:])
    except Exception:
        logger.warning("Failed to add to active_alerts in the SLO agent's memory", exc_info=True)


async def forget_removed_slos(memory: AgentMemory, slo_ids: Collection[str]) -> list[dict[str, object]]:
    """Take removed SLOs out of what the agent's memory shows as current: firing alerts,
    recommendations and incident impacts. Returns the alerts this closed. report_history stays:
    it's what was reported at the time."""
    closed: list[dict[str, object]] = []
    if not slo_ids:
        return closed
    for key in ("active_alerts", "recommendations", "incident_correlations"):
        entries = memory.get(key, []) or []
        if not isinstance(entries, list):
            continue
        kept = [e for e in entries if not (isinstance(e, dict) and e.get("slo_id") in slo_ids)]
        if len(kept) != len(entries):
            await memory.set(key, kept)
            if key == "active_alerts":
                closed = [e for e in entries if isinstance(e, dict) and e.get("slo_id") in slo_ids]
    return closed


async def refuse_if_slo_removed(agent_id: str, action: AgentAction) -> AgentAction | None:
    """An action that was waiting when its SLO was removed, or decided just before: it stops here
    with a sentence, audited. None when it can go on. An alert about several SLOs goes on
    without the removed ones."""
    params = action.params
    sentence = ""
    removed = {slo.id: slo for slo in await storage.list_removed_slos()}
    if action.action_type == "propose_slo":
        subject = slo_subject(
            str(params.get("service", "")), str(params.get("operation", "")) or None,
            str(params.get("slo_type", SloType.AVAILABILITY.value)),
        )
        if any(slo.subject == subject for slo in removed.values()):
            sentence = (
                f"The {subject[2]} SLO for {subject[1] or 'the whole service'} on {subject[0]} was removed, "
                "so the SLO agent doesn't propose it again"
            )
    else:
        entries = params.get("slos") or [params]
        gone = [removed[e["slo_id"]] for e in entries if isinstance(e, dict) and e.get("slo_id") in removed]
        if not gone:
            return None
        kept = [e for e in entries if not (isinstance(e, dict) and e.get("slo_id") in removed)]
        if kept and params.get("slos"):
            action.params = {**kept[0], "slos": kept}
            return None
        sentence = f"SLO {gone[0].name} was removed, so this wasn't done"
    if not sentence:
        return None
    logger.info("Agent %s: %s", agent_id, sentence)
    action.status = "failed"
    action.executed_at = datetime.now(timezone.utc)
    action.result = sentence
    await audit_logger.log_action(
        agent_id=agent_id,
        action_type=action.action_type,
        description=action.description,
        input_data=params,
        output_data={"result": sentence},
        status="failed",
        outcome_detail=sentence,
    )
    return action


@gate_only
async def execute_slo_proposal(
    agent_id: str,
    memory: AgentMemory,
    action: AgentAction,
) -> AgentAction:
    """Create and save an SLO proposal."""
    met_pct = action.params.get("met_pct")
    proposal = SloProposal(
        id=str(ULID()),
        agent_id=agent_id,
        service_name=str(action.params["service"]),
        operation_name=str(action.params["operation"]),
        slo_type=SloType(str(action.params["slo_type"])),
        proposed_target=float(action.params["target"]),  # type: ignore[arg-type]
        reasoning=str(action.params.get("reasoning", action.description)),
        observed_baseline=float(action.params["baseline"]),  # type: ignore[arg-type]
        headroom_pct=float(action.params["headroom_pct"]),  # type: ignore[arg-type]
        provisional=bool(action.params.get("provisional", True)),
        data_hours=float(action.params.get("data_hours", 0.0)),  # type: ignore[arg-type]
        risk=ProposalRisk(str(action.params.get("risk", ProposalRisk.RISKY.value))),
        met_pct=float(met_pct) if met_pct is not None else None,  # type: ignore[arg-type]
        observed_share=action.params.get("observed_share"),  # type: ignore[arg-type]
        observed_share_from=action.params.get("observed_share_from"),  # type: ignore[arg-type]
        observed_share_days=action.params.get("observed_share_days"),  # type: ignore[arg-type]
        agent_target=action.params.get("agent_target"),  # type: ignore[arg-type]
        worded_by=action.worded_by,
    )
    await storage.save_slo_proposal(proposal)
    action.status = "executed"
    action.executed_at = datetime.now(timezone.utc)
    action.result = f"SLO proposal {proposal.id} created"
    await audit_logger.log_action(
        agent_id=agent_id,
        action_type=action.action_type,
        description=action.description,
        input_data=action.params,
        output_data={"proposal_id": proposal.id},
        status="executed",
    )
    await _announce(
        agent_id,
        "slo_proposed",
        {
            "proposal_id": proposal.id,
            "service": proposal.service_name,
            "operation": proposal.operation_name,
            "slo_type": proposal.slo_type.value,
            "target": proposal.proposed_target,
        },
    )
    return action


@gate_only
async def execute_proposal_rechecks(
    agent_id: str,
    memory: AgentMemory,
    action: AgentAction,
) -> AgentAction:
    """Apply the daily re-checks decide() computed (agents/slo/recheck.py).

    A proposal someone accepted, dismissed or edited since is left as it is; one a
    person brought back since keeps their decision, and only its evidence is refreshed.
    """
    now = datetime.now(timezone.utc)
    applied: list[str] = []
    revived: list[str] = []
    for recheck in action.params.get("rechecks", []):  # type: ignore[union-attr]
        proposal = await storage.get_slo_proposal(str(recheck["proposal_id"]))
        if proposal is None or not still_waiting(proposal, now):
            continue
        if proposal.proposed_target != recheck.get("from_target"):
            continue  # a person changed the target since this run read it
        updated = apply_update(proposal, recheck["update"], now)
        await storage.save_slo_proposal(updated)
        applied.append(updated.id)
        if proposal.status == "snoozed":
            revived.append(updated.id)
    action.status = "executed"
    action.executed_at = now
    action.result = f"Re-checked {len(applied)} SLO proposal(s)" + (
        f", {len(revived)} back from a snooze" if revived else ""
    )
    await audit_logger.log_action(
        agent_id=agent_id,
        action_type=action.action_type,
        description=action.description,
        input_data=action.params,
        output_data={"rechecked": applied, "back_from_snooze": revived},
        status="executed",
    )
    if applied:
        await _announce(
            agent_id, "slo_proposals_rechecked", {"proposal_ids": applied, "back_from_snooze": revived},
        )
    return action


def _burn_clause(burn_rate: float | None) -> str:
    return burn_words(None) if burn_rate is None else f"{burn_rate:.1f}x burn rate"


def _on(entry: Mapping[str, object]) -> tuple[str, str | None]:
    """What an alert's SLO is on, as the screens take it: its service, and its operation unless it has none
    or it's named as its service, which is the whole service."""
    service = str(entry.get("service") or "")
    operation = str(entry.get("operation") or "")
    return service, operation if operation and operation != service else None


async def _stored_slos(entries: list[dict[str, object]]) -> dict[str, SloDefinition]:
    """Each SLO whose entry doesn't carry its type or its target, as an alert decided before it did."""
    stored: dict[str, SloDefinition] = {}
    for slo_id in {str(e["slo_id"]) for e in entries if e.get("slo_id") and not (e.get("slo_type") and e.get("statement_short"))}:
        slo = await storage.get_slo(slo_id)
        if slo is not None:
            stored[slo_id] = slo
    return stored


def _stored(entry: Mapping[str, object], stored: Mapping[str, SloDefinition] | None) -> SloDefinition | None:
    return (stored or {}).get(str(entry.get("slo_id", "")))


def _kind(entry: Mapping[str, object], stored: Mapping[str, SloDefinition] | None) -> str:
    """An alert's SLO's type, from its entry, else from the SLO (``stored``)."""
    slo = _stored(entry, stored)
    slo_type = entry.get("slo_type") or (slo.slo_type.value if slo else None)
    return SloType.LATENCY.value if slo_type == SloType.LATENCY.value else SloType.AVAILABILITY.value


def _stored_type(entry: Mapping[str, object], stored: Mapping[str, SloDefinition] | None) -> str:
    """An SLO's type as its entry carries it, else as stored; "" when neither has it (an event's ``slo_type``)."""
    slo = _stored(entry, stored)
    return str(entry.get("slo_type") or (slo.slo_type.value if slo else ""))


def _statement(entry: Mapping[str, object], stored: Mapping[str, SloDefinition] | None) -> str:
    """An alert's SLO's target as the lists show it, "99%" or "99% under 250 ms", from its entry, else from the SLO
    (``stored``); "" when neither has one that reads as a target."""
    slo = _stored(entry, stored)
    statement = entry.get("statement_short") or (slo.statement_short if slo else None)
    return str(statement) if statement and statement != UNREADABLE_STATEMENT else ""


def _target(entry: Mapping[str, object], stored: Mapping[str, SloDefinition] | None) -> str:
    """An alert's SLO's target in brackets, " (99%)" or " (99% under 250 ms)" (``_statement``), else ""."""
    statement = _statement(entry, stored)
    return f" ({statement})" if statement else ""


def _named(entry: Mapping[str, object], stored: Mapping[str, SloDefinition] | None) -> str:
    """An SLO as the screens name it: "GET /cart latency", or "checkout latency" for the whole service."""
    service, operation = _on(entry)
    return f"{operation or service} {_kind(entry, stored)}"


def _named_with_target(entry: Mapping[str, object], stored: Mapping[str, SloDefinition] | None) -> str:
    """An alert's SLO by name and target: "GET /cart latency (99% under 250 ms)"."""
    return _named(entry, stored) + _target(entry, stored)


def _measured(entry: Mapping[str, object]) -> str:
    """What an alert's budget left is followed by: " (measured over 1.1 of 30 days)" while the budget covers less
    than its SLO's window (``budget_span``), else nothing, as for an alert decided before alerts carried it."""
    span = entry.get("budget_span")
    return measured_over(span if isinstance(span, str) else None)


def _figures(entry: Mapping[str, object], severity: str) -> dict[str, str]:
    """The figures an alert's line gives for its worst SLO: the burn over the long window of the alert that
    fired, that window, the budget left with the span it covers when that's less than its window, and the severity. An entry decided before it carried its window has
    the last hour's burn."""
    fired = entry.get("alert_window")
    fired = fired if isinstance(fired, Mapping) else {}
    hours, rate = fired.get("long_window_hours"), fired.get("long_avg_burn_rate")
    if hours is None or rate is None:
        hours, rate = 1, entry.get("burn_rate")
    return {
        "burn": format_burn(float(rate) if rate is not None else math.nan),  # type: ignore[arg-type]
        "window": format_window(float(hours)),  # type: ignore[arg-type]
        "left": format_budget_left(float(entry.get("budget_remaining", 0))),  # type: ignore[arg-type]
        "measured": _measured(entry),
        "severity": severity,
    }


def _also_burning(entries: Sequence[Mapping[str, object]], stored: Mapping[str, SloDefinition] | None) -> str:
    """The SLOs after the worst, up to the cap of names: " Also burning: GET /cart latency (99% under 250 ms),
    checkout availability (99.9%).", or "… and 2 more." past it; "" for one SLO."""
    if len(entries) < 2:
        return ""
    names = [_named_with_target(entry, stored) for entry in entries[1:ALERT_NAMES_LISTED]]
    rest = len(entries) - ALERT_NAMES_LISTED
    return ALERT_ALSO.format(names=", ".join(names)) + (f" and {rest} more." if rest > 0 else ".")


def _clears_in(entry: Mapping[str, object], severity: str) -> timedelta:
    minutes = entry.get(CLEARS_WITHIN)
    if isinstance(minutes, (int, float)) and not isinstance(minutes, bool) and minutes > 0:
        return timedelta(minutes=minutes)
    return clears_within(str(entry.get("severity") or severity)) + _LOOKED_AT_LATE


def _clears_by(entries: Sequence[Mapping[str, object]], severity: str, now: datetime) -> datetime:
    """When the last of these SLOs' alerts clears if nothing burns from ``now`` on, rounded up to five minutes: the
    agent looks once a cycle, so a closer time would promise more than it can keep. Each entry says how long its own
    takes, worked out from its SLO's rows (``CLEARS_WITHIN``); one decided without it takes as long as any alert can."""
    at = now + max(_clears_in(entry, severity) for entry in entries)
    past = (at - datetime.min.replace(tzinfo=timezone.utc)) % _CLOCK_STEP
    return at + (_CLOCK_STEP - past) if past else at


def burn_alert_notice(
    entries: Sequence[Mapping[str, object]], severity: str, stored: Mapping[str, SloDefinition] | None = None,
    now: datetime | None = None,
) -> tuple[str, str]:
    """A burn-rate alert's title and body, from the SLOs that fired on one service, the worst first: its
    figures, then the others by name, and when it clears if the burn stops at ``now`` (the time it's sent; without
    one, this moment). It gives no cause, as the agent looks for none (tests/alert_text.md). Under a title that
    counts them, the body names the worst.
    ``stored``: an SLO whose entry has no type or target, for them."""
    worst = entries[0]
    service, operation = _on(worst)
    figures = _figures(worst, severity)
    if len(entries) >= ALERT_COUNTED_FROM:
        title = ALERT_TITLE_COUNTED.format(count=len(entries), service=service)
        body = ALERT_NAMED.format(name=_named_with_target(worst, stored), **figures)
    else:
        kind, target = _kind(worst, stored), _target(worst, stored)
        title = (
            ALERT_TITLE.format(operation=operation, service=service, kind=kind, target=target) if operation
            else ALERT_TITLE_SERVICE.format(service=service, kind=kind, target=target)
        )
        body = ALERT_BODY.format(**figures)
    now = now or datetime.now(timezone.utc)
    clears = ALERT_CLEARS.format(at=format_clock(_clears_by(entries, severity, now), now))
    return title, body + _also_burning(entries, stored) + clears


def burn_alert_line(
    entries: Sequence[Mapping[str, object]], severity: str, stored: Mapping[str, SloDefinition] | None = None,
) -> str:
    """A burn-rate alert's description, its line in the activity on Home and on the service page: the body
    naming its worst SLO, however many fired, since the line has no title. "POST /pay availability (99.9%) is
    burning at 15× over the last hour, with 62.0% of its budget left. Severity: critical." """
    worst = entries[0]
    line = ALERT_NAMED.format(name=_named_with_target(worst, stored), **_figures(worst, severity))
    return line + _also_burning(entries, stored)


# Severities, the most urgent first: which of an SLO's cleared alerts its words name, and which SLO leads.
CLEARED_SEVERITIES = ("critical", "high", "medium")


def _severity_rank(severity: object) -> int:
    return CLEARED_SEVERITIES.index(severity) if severity in CLEARED_SEVERITIES else len(CLEARED_SEVERITIES)


def cleared_severity(entry: Mapping[str, object]) -> str:
    """The most urgent severity an SLO's clear ends: what its words name and what routes its message."""
    severities = [str(s.get("severity", "")) for s in entry.get("severities") or [] if isinstance(s, Mapping)]  # type: ignore[union-attr]
    return min(severities, key=_severity_rank) if severities else "medium"


def worst_cleared_first(entries: list[dict[str, object]]) -> list[dict[str, object]]:
    """A service's clears, the SLO whose most urgent alert cleared first; one whose burn stopped before one removed."""
    return sorted(entries, key=lambda e: (_severity_rank(cleared_severity(e)), e.get("reason") == "slo_removed"))


def _cleared_figures(entry: Mapping[str, object]) -> dict[str, str]:
    remaining = entry.get("budget_remaining")
    return {
        "left": format_budget_left(float(remaining)) if remaining is not None else "",  # type: ignore[arg-type]
        "measured": _measured(entry),
        "severity": cleared_severity(entry),
    }


def _cleared_named(entry: Mapping[str, object], stored: Mapping[str, SloDefinition] | None) -> str:
    """One SLO's clear, naming it: stopped burning, or removed."""
    name = _named_with_target(entry, stored)
    if entry.get("reason") == "slo_removed":
        return RESOLVED_REMOVED.format(name=name, severity=cleared_severity(entry))
    return RESOLVED_NAMED.format(name=name, **_cleared_figures(entry))


def _also_cleared(entries: list[dict[str, object]], stored: Mapping[str, SloDefinition] | None) -> str:
    """The SLOs after the first, up to the cap of names, as ``_also_burning`` names them."""
    if len(entries) < 2:
        return ""
    names = [_named_with_target(entry, stored) for entry in entries[1:ALERT_NAMES_LISTED]]
    rest = len(entries) - ALERT_NAMES_LISTED
    return RESOLVED_ALSO.format(names=", ".join(names)) + (f" and {rest} more." if rest > 0 else ".")


def _next_after_clear(entries: list[dict[str, object]]) -> str:
    if all(entry.get("reason") == "slo_removed" for entry in entries):
        return RESOLVED_NEXT_REMOVED if len(entries) == 1 else RESOLVED_NEXT_ALL_REMOVED
    return RESOLVED_NEXT if len(entries) == 1 else RESOLVED_NEXT_ANY


def burn_cleared_notice(
    entries: list[dict[str, object]], stored: Mapping[str, SloDefinition] | None = None,
    cleared_at: datetime | None = None,
) -> tuple[str, str]:
    """The resolve message's title and body, from the SLOs on one service whose alerts cleared, the worst first,
    the first's at ``cleared_at`` (without one, this moment). Under a title that counts them, the body names the
    first."""
    first = entries[0]
    now = datetime.now(timezone.utc)
    at = format_clock(cleared_at or now, now)
    service, operation = _on(first)
    if len(entries) >= ALERT_COUNTED_FROM:
        title = RESOLVED_TITLE_COUNTED.format(count=len(entries), service=service)
        body = RESOLVED_BODY_NAMED
    else:
        kind, target = _kind(first, stored), _target(first, stored)
        title = (
            RESOLVED_TITLE.format(operation=operation, service=service, kind=kind, target=target) if operation
            else RESOLVED_TITLE_SERVICE.format(service=service, kind=kind, target=target)
        )
        body = RESOLVED_BODY
    if first.get("reason") == "slo_removed":
        body = RESOLVED_BODY_REMOVED
    body = body.format(name=_named_with_target(first, stored), at=at, **_cleared_figures(first))
    return title, body + _also_cleared(entries, stored) + _next_after_clear(entries)


def burn_cleared_line(entries: list[dict[str, object]], stored: Mapping[str, SloDefinition] | None = None) -> str:
    """The clear's line in the activity on Home and on the service page: its first SLO by name, then the others."""
    return _cleared_named(entries[0], stored) + _also_cleared(entries, stored)


def _target_words(params: Mapping[str, object], key: str) -> str | None:
    """A target from a recommendation's params as the SLO page states it ("99.7%", "99% under 250 ms"), else in
    its unit; None for no target (a warning past the cap)."""
    statement = params.get(f"{key}_statement")
    if statement:
        return str(statement)
    value = params.get(key)
    if value is None:
        return None
    try:
        return format_slo_target(str(params.get("slo_type", "")), float(value))  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return str(value)


def _suggested(params: Mapping[str, object], tighter: bool) -> tuple[str | None, str]:
    """The target a recommendation or warning suggests (None for none) and the one it would replace ("—" if
    the params have none)."""
    new_key, old_key = ("new_target", "old_target") if tighter else ("suggested_target", "current_target")
    return _target_words(params, new_key), _target_words(params, old_key) or "—"


def _mean(params: Mapping[str, object], week: str) -> float:
    """A week's mean of its hourly readings behind a suggestion, as measured; to 6 places (``{week}_avg``) in
    params without it."""
    value = params.get(f"{week}_mean")
    return float(params[f"{week}_avg"] if value is None else value)  # type: ignore[arg-type]


def _moved(params: Mapping[str, object], tighter: bool) -> str:
    """The figures behind a suggestion: the average hourly error rate or p99 over the last days the agent compares,
    from the days before, as the services page shows them. "" without them."""
    try:
        current, previous = _mean(params, "current"), _mean(params, "previous")
    except (KeyError, TypeError, ValueError):
        return ""
    latency = _kind(params, None) == SloType.LATENCY.value
    shown = format_p99 if latency else format_error_rate
    return (P99_MOVED if latency else ERRORS_MOVED).format(
        moved="fell" if tighter else "rose", current=shown(current), previous=shown(previous), days=SHIFT_DAYS,
    )


def _allows(params: Mapping[str, object]) -> str:
    """What an availability SLO's current target lets fail: "Its target allows 1%." at 99%. "" for latency."""
    if _kind(params, None) != SloType.AVAILABILITY.value:
        return ""
    try:
        target = float(params["current_target"])  # type: ignore[arg-type]
    except (KeyError, TypeError, ValueError):
        return ""
    return TARGET_ALLOWS.format(allowed=format_objective(round(1.0 - target, 10)))


def suggestion_notice(params: Mapping[str, object], *, tighter: bool) -> tuple[str, str]:
    """A target recommendation's (``tighter``) or risk warning's title and body, from its action's params.
    "POST /pay on checkout could hold a tighter availability target" over "Suggested target: 99.7% in place of
    99.5%. Its hourly error rate fell to an average of 0.10% over the last 7 days, from 0.50% the 7 days before."
    A warning past the cap has the agent's words for that (``past_cap``) for its body."""
    service, operation = _on(params)
    kind = _kind(params, None)
    if operation:
        title = (TIGHTER_TITLE if tighter else AT_RISK_TITLE).format(operation=operation, service=service, kind=kind)
    else:
        title = (TIGHTER_TITLE_SERVICE if tighter else AT_RISK_TITLE_SERVICE).format(service=service, kind=kind)
    new, old = _suggested(params, tighter)
    if new is None and params.get("past_cap"):
        return title, str(params["past_cap"])
    sentences = (
        SUGGESTED_BODY.format(new=new, old=old) if new is not None else "",
        _moved(params, tighter),
        "" if tighter else _allows(params),
    )
    return title, " ".join(sentence for sentence in sentences if sentence)


def suggestion_line(params: Mapping[str, object], *, tighter: bool) -> str:
    """A target recommendation's (``tighter``) or risk warning's description, its line in the activity on Home
    and on the service page, which has no title: "Suggested 99.7% in place of 99.5% for POST /pay
    availability.", or "No new target suggested for POST /pay latency." past the cap."""
    new, old = _suggested(params, tighter)
    name = _named(params, None)
    return NONE_SUGGESTED_LINE.format(name=name) if new is None else SUGGESTED_LINE.format(new=new, old=old, name=name)


def _burn_alert(entries: list[Entry], stored: Mapping[str, SloDefinition], now: datetime) -> Alert:
    """A burn alert's notice about these SLOs, sent at ``now``, as bad as the worst of them, leading to its page; and
    for a channel that keeps an alert open, the trigger that opens or updates its outage's (``_page_triggers``)."""
    severity = str(entries[0].get("severity", "medium"))
    title, body = burn_alert_notice(entries, severity, stored, now)
    return Alert(
        subject=title, body=body, severity=inbox_severity(severity), link=_slo_page(entries[0].get("slo_id")),
        page=_page_triggers(entries, stored, now),
    )


def _page_triggers(
    entries: Sequence[Entry], stored: Mapping[str, SloDefinition], now: datetime,
) -> tuple[AlertEvent, ...]:
    """One trigger per outage (``outage_key``) a critical or high SLO in the alert belongs to, from the worst of them:
    the same alert on the channel for every SLO burning on the service and as it goes from high to critical, and a new
    one after a resolve. Its summary is what the alert says of that SLO, title and body; nothing of the tenant."""
    tenant_id = get_tenant_id()
    worst: dict[str, Entry] = {}
    for entry in sorted(entries, key=lambda e: _severity_rank(e.get("severity"))):
        if entry.get("slo_id") and goes_to_channels(inbox_severity(entry.get("severity", "medium"))):
            worst.setdefault(outage_key(tenant_id, str(entry.get("service") or "")), entry)
    events: list[AlertEvent] = []
    for key, entry in worst.items():
        severity, slo_id = str(entry.get("severity")), str(entry.get("slo_id"))
        title, body = burn_alert_notice([entry], severity, stored, now)
        figures = _figures(entry, severity)
        service, operation = str(entry.get("service") or ""), str(entry.get("operation") or "")
        events.append(AlertEvent(
            action="trigger", dedup_key=key, severity=severity,
            summary=page_summary(title, body), source=service, component=operation,
            group=service, event_class=BURN_EVENT_CLASS, link=_slo_page(slo_id),
            details={
                "slo": str(entry.get("slo_name") or slo_id), "service": service, "operation": operation,
                "slo_type": _stored_type(entry, stored), "severity": severity,
                "burn": figures["burn"], "over_the_last": figures["window"], "budget_left": figures["left"],
                **({"measured_over": figures["measured"].strip(" ()")} if figures["measured"] else {}),
            },
        ))
    return tuple(events)


def _page_resolves(
    entries: Sequence[Entry], stored: Mapping[str, SloDefinition], cleared_at: datetime,
) -> tuple[AlertEvent, ...]:
    """One resolve per outage these clears end (``ENDS_OUTAGE``). A clear that leaves a burn alert open on the
    service, critical gone and high still burning or another SLO's, resolves nothing: the channel's alert stays."""
    tenant_id = get_tenant_id()
    events: dict[str, AlertEvent] = {}
    for entry in entries:
        service = str(entry.get("service") or "")
        if entry.get(ENDS_OUTAGE) is not True or outage_key(tenant_id, service) in events:
            continue
        title, body = burn_cleared_notice([dict(entry)], stored, cleared_at)
        events[outage_key(tenant_id, service)] = AlertEvent(
            action="resolve", dedup_key=outage_key(tenant_id, service), severity=cleared_severity(entry),
            summary=page_summary(title, body), source=service,
        )
    return tuple(events.values())


# The open burn-rate alerts (OPEN_BURN_ALERTS, platform/slo/burn_events.py) under record-only: the agent's own
# copy of them (the key cadence_key gives it there): started from the real one the first time a recorded alert or
# clear changes it, or the first time a run moves an alert's wait in it, and changed only by what's recorded, so
# that a recorded burn that stops records its clear, as the acting agent would clear it, while the real set stays
# as the acting agent left it. An agent that acts drops the copy, and the clears recorded for alerts still open
# (forget_recorded_open_burns): the next record-only spell starts again from the real set.
RECORDED_OPEN_BURN_ALERTS = f"{WOULD_HAVE_PREFIX}{OPEN_BURN_ALERTS}"

def clear_held_back(stamp: object, fired_at: str, now: datetime, *, records_only: bool, wait: timedelta) -> bool:
    """Whether a clear of the alert that fired at ``fired_at`` is held back by the one already decided for it.
    Under record-only, while that alert stays open: each clear is recorded once. When acting, while it stays open
    if that clear ran (it couldn't take the alert out of the open ones, and its cleared event and resolve message
    already went out), else for ``wait``, the severity's short window (``clear_wait``): a clear that never took
    its alert out of OPEN_BURN_ALERTS (the cycle stopped before it ran) is decided again after it, so its cleared
    event still goes out."""
    if not clear_decided(stamp, fired_at):
        return False
    if records_only or stamp.get("ran") is True:  # type: ignore[union-attr]
        return True
    try:
        at = datetime.fromisoformat(str(stamp.get("at")))  # type: ignore[union-attr]
    except (TypeError, ValueError):
        return False
    return now - (at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)) < wait


def _number(value: object, default: float) -> float:
    try:
        return default if value is None else float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default


def burn_alert_fired(
    tenant_id: str, entry: Mapping[str, object], severity: str, fired_at: str,
    stored: Mapping[str, SloDefinition] | None = None,
) -> BurnAlertFired:
    """What ``SLO_BURN_ALERT_FIRED`` carries for one SLO of a burn-rate alert, from its entry. An entry decided
    before entries carried the window that fired has its severity's row of the table, at the last hour's burn."""
    fired = entry.get("alert_window")
    fired = fired if isinstance(fired, Mapping) else {}
    row = next((w for w in ALERT_WINDOWS if w.severity == severity), None)
    last_hour = burn_or_none(entry.get("burn_rate"))
    slo_id = str(entry.get("slo_id") or "")
    return burn_alert_fired_data(
        tenant_id=tenant_id,
        slo_id=slo_id,
        slo_name=str(entry.get("slo_name") or ""),
        service=str(entry.get("service") or ""),
        operation=str(entry.get("operation") or ""),
        slo_type=_stored_type(entry, stored),
        severity=severity,
        long_window_hours=_number(fired.get("long_window_hours"), row.long.total_seconds() / 3600 if row else 0.0),
        short_window_minutes=_number(fired.get("short_window_minutes"), row.short.total_seconds() / 60 if row else 0.0),
        long_burn_rate=_number(fired.get("long_avg_burn_rate"), last_hour or 0.0),
        short_burn_rate=_number(fired.get("short_avg_burn_rate"), last_hour or 0.0),
        burn_rate=last_hour,
        budget_remaining=_number(entry.get("budget_remaining"), 0.0),
        projected_exhaustion_hours=burn_or_none(entry.get("projected_exhaustion_hours")),
        fired_at=fired_at,
    )


async def _publish_burn_event(agent_id: str, event_type: EventType, data: Mapping[str, object]) -> None:
    """One burn event on the agent event bus, keyed by its dedup_key. Like ``_announce``, an event that can't
    go out doesn't change how the action ended."""
    try:
        await coordinator.publish_event(AgentEvent(
            event_type=event_type,
            source_agent=agent_id,
            data=dict(data),
            correlation_id=str(data.get("dedup_key", "")),
            tenant_id=get_tenant_id(),
        ))
    except Exception:
        logger.warning("Agent %s: failed to publish %s", agent_id, event_type.value, exc_info=True)


def _read_open(memory: AgentMemory, key: str) -> object:
    """``key`` from the agent's memory, None when it can't be read: a memory that can't be read has nothing open,
    and never stops an alert, a clear or the run (the exception's type is logged)."""
    try:
        return memory.get(key)
    except Exception as exc:
        logger.warning("Couldn't read %s from the SLO agent's memory (%s): taken as none open", key, type(exc).__name__)
        return None


def open_burn_alerts(memory: AgentMemory, key: str = OPEN_BURN_ALERTS) -> OpenBurnAlerts:
    """The agent's open burn-rate alerts (``OPEN_BURN_ALERTS``, or ``key``), leaving out anything that isn't one;
    none when its memory can't be read."""
    return open_alerts(_read_open(memory, key))


def recorded_open_burns(memory: AgentMemory) -> OpenBurnAlerts:
    """The open burn-rate alerts as a record-only agent sees them: its copy (``RECORDED_OPEN_BURN_ALERTS``), or
    the real ones until something it recorded, or an alert's wait it moved (``note_quiet_time``), made the copy."""
    if _read_open(memory, RECORDED_OPEN_BURN_ALERTS) is None:
        return open_burn_alerts(memory)
    return open_burn_alerts(memory, RECORDED_OPEN_BURN_ALERTS)


async def _save_open(memory: AgentMemory, key: str, value: object) -> None:
    """Write the open alerts (``OPEN_BURN_ALERTS``), the record-only copy, or the stamp of a clear only recorded.
    AgentMemory.set changes this process's copy before it saves the row, so a save that fails leaves the agent
    holding ``value`` and storage the old row: the key is then marked unsaved (set_sync), and the memory.save() at
    the end of learn() writes it again, from the copy as it is then, on this run or the next one that gets that far,
    until one succeeds. A run that observes nothing (as with no services) or fails never gets there. A save cut short
    by a cancelled run is kept the same way. Raises what set raised."""
    try:
        await memory.set(key, value)
    except BaseException:
        memory.set_sync(key, value)
        raise


async def forget_recorded_open_burns(memory: AgentMemory) -> None:
    """An agent that acts keeps no record-only copy of the open alerts (``RECORDED_OPEN_BURN_ALERTS``). An agent
    that acts again after recording: what it measured while recording isn't its own, so each real alert's wait
    (``QUIET_SECONDS``, ``LAST_QUIET_AT``) starts again, and the clears it recorded for alerts still open go (their
    "would have" ``burn_cleared_stamp``), so the next record-only spell can record those alerts' clears again. The
    record-only copy goes only once all that is saved, so a restart in between does it again."""
    if _read_open(memory, RECORDED_OPEN_BURN_ALERTS) is None:
        return
    try:
        real = open_burn_alerts(memory)
        for severities in real.values():
            for alert in severities.values():
                alert.pop(QUIET_SECONDS, None)
                alert.pop(LAST_QUIET_AT, None)
        # Every time, whether or not one had a wait: after a save that failed, this process's set is already
        # stripped, and only writing it again gets it into storage. The same for a clear's stamp below, once it has
        # been written at all.
        await _save_open(memory, OPEN_BURN_ALERTS, real)
    except Exception:
        logger.warning("Failed to start the burn alerts' waits again in the SLO agent's memory", exc_info=True)
        return
    try:
        for slo_id, severities in real.items():
            for severity in severities:
                stamp = f"{WOULD_HAVE_PREFIX}{burn_cleared_stamp(slo_id, severity)}"
                if memory.get(stamp, False) is not False:  # absent: no clear of it was ever recorded
                    await _save_open(memory, stamp, None)
    except Exception:
        logger.warning("Failed to drop the recorded clears of open burn alerts from the SLO agent's memory", exc_info=True)
        return
    try:
        await _save_open(memory, RECORDED_OPEN_BURN_ALERTS, None)
    except Exception:
        logger.warning("Failed to drop the record-only open burn alerts from the SLO agent's memory", exc_info=True)


class QuietMark(NamedTuple):
    """What a run changes in one open alert's wait (``QUIET_SECONDS``, ``LAST_QUIET_AT``): a measured quiet run
    writes both (``last_quiet_at`` set); any other run drops ``LAST_QUIET_AT``, and a burn (``restarts``)
    ``QUIET_SECONDS`` too."""

    slo_id: str
    severity: str
    fired_at: str  # the entry's fired_at as read
    seen: tuple[object, object]  # the entry's quiet_seconds and last_quiet_at as read, raw (None when absent)
    quiet_seconds: float | None  # a measured quiet run: the measured quiet time counted, to write; else None
    last_quiet_at: str | None  # a measured quiet run: the run's time, to write; None for a run that drops
    restarts: bool = False  # a run that drops: the counted time goes too


async def note_quiet_time(memory: AgentMemory, marks: Collection[QuietMark], *, records_only: bool) -> None:
    """Move the open alerts' waits (``QUIET_SECONDS``, ``LAST_QUIET_AT``) as this run measured them: in
    ``OPEN_BURN_ALERTS``, or under record-only in its copy (``RECORDED_OPEN_BURN_ALERTS``, made from the real set
    the first time). A mark changes only the alert it was worked out from (same fired_at). A measured quiet run's
    mark is written only if the two values it saw are still there: another run may have moved them since, and
    its count started from what it saw. A drop is applied whatever it saw, since it only ever moves a clear
    later, so a quiet run that overlapped a burn or a run without a measure can't keep its count going across
    it. Written once, only when something changed. A save that fails is logged: this process goes on with the
    new wait, and the save is tried again at the end of the next run that gets there (``_save_open``)."""
    try:
        alerts = recorded_open_burns(memory) if records_only else open_burn_alerts(memory)
        changed = False
        for mark in marks:
            entry = alerts.get(mark.slo_id, {}).get(mark.severity)
            if entry is None or str(entry.get("fired_at") or "") != mark.fired_at:
                continue
            if mark.last_quiet_at is None:
                for key in (QUIET_SECONDS, LAST_QUIET_AT) if mark.restarts else (LAST_QUIET_AT,):
                    if key in entry:
                        del entry[key]
                        changed = True
                continue
            if (entry.get(QUIET_SECONDS), entry.get(LAST_QUIET_AT)) != mark.seen:
                continue
            entry[QUIET_SECONDS], entry[LAST_QUIET_AT] = mark.quiet_seconds, mark.last_quiet_at
            changed = True
        if changed:
            await _save_open(memory, RECORDED_OPEN_BURN_ALERTS if records_only else OPEN_BURN_ALERTS, alerts)
    except Exception:
        logger.warning("Failed to keep the burn alerts' waits in the SLO agent's memory", exc_info=True)


async def _remember_open_burns(
    memory: AgentMemory, fired: Collection[Mapping[str, object]], *, records_only: bool = False,
) -> None:
    """Keep each SLO and severity that fired in ``OPEN_BURN_ALERTS`` (only recorded: in the record-only copy), at
    the fired_at its event carried (the first, while it's open: ``still_open_since``). Each entry is written
    whole, so a fire also drops its wait (``QUIET_SECONDS``, ``LAST_QUIET_AT``). A memory that can't be
    written doesn't change how the action ended: it's logged, and saved again at the end of the next run that
    gets there (``_save_open``)."""
    if not fired:
        return
    try:
        alerts = recorded_open_burns(memory) if records_only else open_burn_alerts(memory)
        for data in fired:
            severities = alerts.setdefault(str(data["slo_id"]), {})
            severities[str(data["severity"])] = {
                "fired_at": data["fired_at"],
                "slo_name": data["slo_name"],
                "service": data["service"],
                "operation": data["operation"],
                "slo_type": data["slo_type"],
                # Its target as the alert named it, for the resolve to name the same (the SLO may change or go)
                **({"statement_short": data["statement_short"]} if data.get("statement_short") else {}),
            }
        await _save_open(memory, RECORDED_OPEN_BURN_ALERTS if records_only else OPEN_BURN_ALERTS, alerts)
    except Exception:
        logger.warning("Failed to keep the open burn alerts in the SLO agent's memory", exc_info=True)


@gate_only
async def execute_burn_rate_alert(
    agent_id: str,
    memory: AgentMemory,
    action: AgentAction,
) -> AgentAction:
    """Raise a burn rate alert: its audit row, its events, and its notice to the bell and, by its severity, to
    the tenant's channels (``notification_service.send_alert``).

    One decided again because somebody missed it (``finishes``, see ``alert_delivery``) goes to whoever is
    still owed it and is the same alert: no second row, event or entry."""
    # One action per service a run: the worst SLO's params, and every SLO that fired in "slos".
    entries = action.params.get("slos") or [action.params]
    try:
        stored = await _stored_slos(entries)
    except Exception:
        logger.warning("Failed to read the SLOs for the burn rate alert on %s", action.params.get("service", ""))
        stored = {}
    now = datetime.now(timezone.utc)
    delivery = BurnAlertDelivery(memory, action, entries, lambda owed: _burn_alert(owed, stored, now))
    if delivery.entries and len(delivery.entries) < len(entries):
        action.params = {**delivery.entries[0], "slos": delivery.entries}
    entries = delivery.entries
    try:
        await delivery.save_stamps()
        if action.finishes:
            action.status = "executed"
            action.executed_at = datetime.now(timezone.utc)
            action.result = "Sent the burn rate alert again to whoever missed it"
        else:
            # Before it's sent: one whose row or entry can't be written is decided again, for everyone.
            await _record_burn_alert(agent_id, memory, action, entries, stored)
            await _remember_burn_alert(memory, action, entries)
        await _send_burn_alert(action, delivery)
    except asyncio.CancelledError:  # the server is stopping
        await delivery.give_up_unless_handed_over()
        raise
    return action


async def _send_burn_alert(action: AgentAction, delivery: BurnAlertDelivery) -> None:
    try:
        await notification_service.send_alert(delivery, recipient="ops-team", event_type="slo_alert")
    except Exception as exc:
        logger.warning(
            "Failed to send burn rate alert notification for %s: %s", action.params.get("slo_name", "unknown"), type(exc).__name__,
        )
        await delivery.give_up_unless_handed_over()


async def _record_burn_alert(
    agent_id: str, memory: AgentMemory, action: AgentAction, entries: Sequence[Mapping[str, object]],
    stored: Mapping[str, SloDefinition],
) -> None:
    """A new alert's result, audit row and events.

    Each SLO and severity the alert names is kept open (``OPEN_BURN_ALERTS``) at the time it first fired, and its
    row carries that time in each SLO's ``fired_at``: an alert raised again while its burn goes on (after its long
    window) is the same alert. ``SLO_BURN_ALERT_FIRED`` goes out once, for the SLOs and severities this alert opens,
    after they're saved as open: a consumer that reads the open alerts (``open_burn_alert_keys``) finds each one its
    event announces."""
    severity = str(action.params.get("severity", "medium"))
    # The last hour's burn; None without requests in it, though a longer window can still fire.
    burn_rate = burn_or_none(action.params.get("burn_rate"))
    others = f" and {len(entries) - 1} more on {action.params.get('service', '')}" if len(entries) > 1 else ""
    action.status = "executed"
    action.executed_at = datetime.now(timezone.utc)
    fired, opened_now, entries = _fired_now(memory, entries, severity, action.executed_at.isoformat(), stored)
    action.params = {**action.params, **({"fired_at": entries[0]["fired_at"]} if entries else {}),
                     **({"slos": entries} if "slos" in action.params else {})}
    action.result = (
        f"Burn rate alert [{severity.upper()}] fired for SLO "
        f"{action.params.get('slo_name', 'unknown')}{others}: "
        f"{_burn_clause(burn_rate)}, "
        f"{float(action.params.get('budget_remaining', 0)) * 100:.1f}% "
        f"budget remaining{_measured(action.params)}"
    )
    # Its row says what its notice says, of the SLOs it alerts on now: one removed meanwhile is gone from both.
    action.description = burn_alert_line(entries, severity, stored)
    await audit_logger.log_action(
        agent_id=agent_id,
        action_type=action.action_type,
        description=action.description,
        input_data=action.params,
        status="executed",
    )
    for entry in entries:
        await _announce(
            agent_id,
            "budget_alert",
            {
                "slo_id": entry.get("slo_id", ""),
                "slo_name": entry.get("slo_name", ""),
                "service": entry.get("service", ""),
                "operation": entry.get("operation", ""),
                "burn_rate": entry.get("burn_rate", 0),
                "budget_remaining": entry.get("budget_remaining", 0),
                # The span that budget covers, when it's less than the SLO's window (left out over the whole)
                **measured_over_field(entry["budget_span"] if isinstance(entry.get("budget_span"), str) else None),
                "severity": entry.get("severity", severity),
                "alert_window": entry.get("alert_window", {}),
            },
        )
    # A save that fails is logged and tried again later (_save_open), and the events still go out: the alert was
    # decided and audited.
    targets = {str(entry.get("slo_id")): _statement(entry, stored) for entry in entries}
    await _remember_open_burns(memory, [{**data, "statement_short": targets.get(data["slo_id"], "")} for data in fired])
    for data in opened_now:
        await record_burn_change(agent_id, AlertChange.FIRED, data)
        await _publish_burn_event(agent_id, EventType.SLO_BURN_ALERT_FIRED, data)


def _fired_now(
    memory: AgentMemory, entries: Sequence[Mapping[str, object]], severity: str, now: str,
    stored: Mapping[str, SloDefinition],
) -> tuple[list[BurnAlertFired], list[BurnAlertFired], list[dict[str, object]]]:
    """What a new alert's SLOs fired: every one's event data, those this alert opens (none of the SLO's alerts of
    that severity is open), and the entries with the time each first fired (``fired_at``)."""
    tenant_id = get_tenant_id()
    opened = open_burn_alerts(memory)  # none open when the memory can't be read
    fired: list[BurnAlertFired] = []
    opened_now: list[BurnAlertFired] = []
    dated: list[dict[str, object]] = []
    for entry in entries:
        since = ""
        if entry.get("slo_id"):
            entry_severity = str(entry.get("severity", severity))
            try:
                since = still_open_since(opened, str(entry["slo_id"]), entry_severity, lambda key: memory.get(key))
                data = burn_alert_fired(tenant_id, entry, entry_severity, since or now, stored)
            except Exception:
                logger.warning("No burn event for SLO %s", entry.get("slo_id"), exc_info=True)
            else:
                fired.append(data)
                if not since:
                    opened_now.append(data)
        dated.append({**entry, "fired_at": since or now})
    return fired, opened_now, dated


async def _remember_burn_alert(memory: AgentMemory, action: AgentAction, entries: Sequence[Mapping[str, object]]) -> None:
    """A new alert in ``active_alerts``: observe() takes each out when its row stops firing."""
    severity = str(action.params.get("severity", "medium"))
    await _remember_active_alerts(
        memory,
        [
            {
                "slo_id": entry.get("slo_id", ""),
                "slo_name": entry.get("slo_name", ""),
                "service": entry.get("service", ""),
                "operation": entry.get("operation", ""),
                "severity": entry.get("severity", severity),
                "burn_rate": entry.get("burn_rate", 0),
                "budget_remaining": entry.get("budget_remaining", 0),
                # The span that budget covers, when it's less than the SLO's window (left out over the whole)
                **measured_over_field(entry["budget_span"] if isinstance(entry.get("budget_span"), str) else None),
                "alert_window": entry.get("alert_window", {}),
                "projected_exhaustion_hours": entry.get("projected_exhaustion_hours"),
                "fired_at": datetime.now(timezone.utc).isoformat(),
            }
            for entry in entries
        ],
        max_items=50,
    )


async def _forget_open_burns(
    memory: AgentMemory, cleared: list[tuple[str, str, str]], *, records_only: bool = False,
) -> None:
    """Take what cleared out of ``OPEN_BURN_ALERTS`` (only recorded: out of the record-only copy): each (SLO,
    severity, fired_at), only while it's the alert that fired then. An SLO with none left goes. A memory that
    can't be written is logged, as ``_remember_open_burns``."""
    try:
        alerts = recorded_open_burns(memory) if records_only else open_burn_alerts(memory)
        for slo_id, severity, fired_at in cleared:
            severities = alerts.get(slo_id, {})
            if severity in severities and str(severities[severity].get("fired_at") or "") == fired_at:
                del severities[severity]
            if not severities:
                alerts.pop(slo_id, None)
        await _save_open(memory, RECORDED_OPEN_BURN_ALERTS if records_only else OPEN_BURN_ALERTS, alerts)
    except Exception:
        logger.warning("Failed to take cleared burn alerts out of the SLO agent's memory", exc_info=True)


def _undecided(
    opened: Mapping[str, Mapping[str, Mapping[str, object]]], slo_id: str, clear_stamp: Callable[[str], object],
) -> set[str]:
    """The severities of ``slo_id`` listed in ``opened`` whose clear wasn't decided (open_burn_alert_keys's rule):
    their alerts are still out. A stamp that can't be read is no clear decided."""
    undecided: set[str] = set()
    for severity, alert in opened.get(slo_id, {}).items():
        try:
            stamp = clear_stamp(burn_cleared_stamp(slo_id, severity))
        except Exception:
            stamp = None
        if not clear_decided(stamp, str(alert.get("fired_at") or "")):
            undecided.add(severity)
    return undecided


async def _give_back_alert_stamps(
    memory: AgentMemory, slo_ids: Collection[str], *, keep: Mapping[str, Collection[str]] | None = None,
    records_only: bool = False,
) -> None:
    """Give back the cadence stamps of each SLO's burn-rate alerts (``alert_fired_<slo>_<severity>``), but for the
    severities in ``keep[slo_id]``: alerts of the SLO still open, whose clear wasn't decided. A cleared alert has
    no page still out: a burn that comes back within the long window fires a new alert, rather than being held
    back (``_alert_held_back``) while its cleared event says it stopped. One still open, waiting out its own
    severity's wait, keeps holding back its rows. Only recorded, its "would have" stamps: the real ones stay as
    the acting agent left them. A stamp that can't be read or given back is logged."""
    prefix = WOULD_HAVE_PREFIX if records_only else ""
    for slo_id in slo_ids:
        kept = (keep or {}).get(slo_id, ())
        for severity in dict.fromkeys(row.severity for row in ALERT_WINDOWS):
            if severity in kept:
                continue
            key = f"{prefix}alert_fired_{slo_id}_{severity}"
            try:
                if memory.get(key) is None:
                    continue
                await memory.set(key, None)
            except Exception:
                logger.warning("Failed to give back the burn alert stamp %s", key, exc_info=True)


async def _mark_clears_ran(memory: AgentMemory, cleared: list[tuple[str, str, str]], at: str) -> None:
    """Mark each clear's stamp (``burn_cleared_stamp``) as ran, once its cleared events went out: if its alert
    can't be taken out of the open ones, ``clear_held_back`` holds it while that alert stays open, so a restart
    doesn't send its cleared event and resolve message again. A stamp that can't be written is logged."""
    for slo_id, severity, fired_at in cleared:
        try:
            await memory.set(burn_cleared_stamp(slo_id, severity), {"fired_at": fired_at, "at": at, "ran": True})
        except Exception:
            logger.warning("Failed to mark the clear of SLO %s (%s) as ran", slo_id, severity, exc_info=True)


def _cleared_alerts(action: AgentAction) -> list[tuple[str, str, str]]:
    """Each (SLO, severity, fired_at) a clear action ends."""
    return [
        (str(entry.get("slo_id") or ""), str(one.get("severity", "")), str(one.get("fired_at", "")))
        for entry in action.params.get("slos") or [action.params] if isinstance(entry, Mapping) and entry.get("slo_id")
        for one in entry.get("severities") or [] if isinstance(one, Mapping)
    ]


async def record_burn_alert_opened(
    memory: AgentMemory, action: AgentAction, clear_stamp: Callable[[str], object],
) -> None:
    """A burn-rate alert only recorded (record-only): its SLOs open in the record-only copy of the open alerts
    (``RECORDED_OPEN_BURN_ALERTS``), as ``execute_burn_rate_alert`` opens them in the real set, so that its burn
    stopping records a clear. One already open keeps its first fired_at. ``clear_stamp``: the clear stamps as
    record-only reads them (the agent's cadence_stamp). Nothing that can't be read or written stops anything."""
    severity = str(action.params.get("severity", "medium"))
    now = datetime.now(timezone.utc).isoformat()
    opened = recorded_open_burns(memory)
    fired: list[dict[str, object]] = []
    for entry in action.params.get("slos") or [action.params]:
        if not isinstance(entry, Mapping) or not entry.get("slo_id"):
            continue
        slo_id, entry_severity = str(entry["slo_id"]), str(entry.get("severity", severity))
        fired.append({
            "slo_id": slo_id,
            "severity": entry_severity,
            "fired_at": still_open_since(opened, slo_id, entry_severity, clear_stamp) or now,
            "slo_name": str(entry.get("slo_name") or ""),
            "service": str(entry.get("service") or ""),
            "operation": str(entry.get("operation") or ""),
            "slo_type": str(entry.get("slo_type") or ""),
            "statement_short": str(entry.get("statement_short") or ""),
        })
    await _remember_open_burns(memory, fired, records_only=True)


async def record_burn_alert_cleared(
    memory: AgentMemory, action: AgentAction, clear_stamp: Callable[[str], object],
) -> None:
    """A clear only recorded (record-only): what it ends leaves the record-only copy of the open alerts, and its
    SLOs' "would have" alert stamps are given back but for the alerts still open in the copy, as
    ``execute_burn_rate_alert_cleared`` does for real. Nothing is published or sent, and the real open set and
    stamps stay as they are. ``clear_stamp``: the clear stamps as record-only reads them (the agent's
    cadence_stamp)."""
    cleared = _cleared_alerts(action)
    slo_ids = {slo_id for slo_id, _, _ in cleared}
    await _forget_open_burns(memory, cleared, records_only=True)
    opened = recorded_open_burns(memory)
    keep = {slo_id: _undecided(opened, slo_id, clear_stamp) for slo_id in slo_ids}
    await _give_back_alert_stamps(memory, slo_ids, keep=keep, records_only=True)


async def _read_open_again(memory: AgentMemory) -> None:
    """``OPEN_BURN_ALERTS`` as storage holds it, before a clear reads it: a clear that a person approved can run in a
    process other than the one whose cycle fired since. A read that fails leaves this process's copy."""
    try:
        await memory.reload_prefix(OPEN_BURN_ALERTS)
    except Exception as exc:
        logger.warning("Couldn't read the open burn alerts again before a clear (%s)", type(exc).__name__)


def _still_to_clear(
    entries: list[dict[str, object]], opened: Mapping[str, Mapping[str, Mapping[str, object]]],
) -> list[dict[str, object]]:
    """``entries`` (a clear's SLOs) without the severities whose open alert is another one by now: its fired_at isn't
    the one the clear ends. A clear can run long after it was decided (it waited for approval), and a burn that came
    back meanwhile fired a new alert for the same SLO and severity, which this clear mustn't end. One no longer listed
    stays in. An SLO left with none goes."""
    kept: list[dict[str, object]] = []
    for entry in entries:
        severities = entry.get("severities") or []
        now_open = opened.get(str(entry.get("slo_id") or ""), {})
        left = [
            one for one in severities  # type: ignore[union-attr]
            if not isinstance(one, Mapping) or str(one.get("severity", "")) not in now_open
            or str(now_open[str(one.get("severity", ""))].get("fired_at") or "") == str(one.get("fired_at") or "")
        ]
        if len(left) == len(severities):  # type: ignore[arg-type]
            kept.append(entry)
        elif left:
            kept.append({**entry, "severities": left})
    return kept


def _services_left_open(memory: AgentMemory, entries: Sequence[Mapping[str, object]]) -> set[str] | None:
    """The services a burn alert is still out on once ``entries`` (a clear's SLOs and severities) are cleared: any
    listed alert whose clear wasn't decided (``_undecided``), other than these. A cleared event on any other service
    ends its outage (``ends_outage``). None when the open alerts can't be read: whether one is left isn't known, so
    no event ends an outage."""
    try:
        value = memory.get(OPEN_BURN_ALERTS)
    except Exception as exc:
        logger.warning("Couldn't read the open burn alerts to see what a clear leaves open (%s)", type(exc).__name__)
        return None
    if value is not None and not isinstance(value, Mapping):
        return None
    ending = {
        (str(entry.get("slo_id") or ""), str(one.get("severity", "")))
        for entry in entries for one in entry.get("severities") or []  # type: ignore[union-attr]
        if isinstance(one, Mapping)
    }
    opened = open_alerts(value)
    services: set[str] = set()
    for slo_id, severities in opened.items():
        undecided = _undecided(opened, slo_id, lambda key: memory.get(key))
        services.update(
            str(alert.get("service") or "") for severity, alert in severities.items()
            if severity in undecided and (slo_id, severity) not in ending
        )
    return services


@gate_only
async def execute_burn_rate_alert_cleared(
    agent_id: str,
    memory: AgentMemory,
    action: AgentAction,
) -> AgentAction:
    """Clear the burn-rate alerts of the SLOs on one service that stopped burning or were removed: one audit row,
    one ``SLO_BURN_CLEARED`` event per SLO and severity, the open alerts forgotten and their alerts' stamps given
    back (``_give_back_alert_stamps``), then the resolve message, shown in the bell as info. A severity whose alert fired anew since the clear was decided is left out of all of
    it (``_still_to_clear``); with none left nothing is done, and the action's result says so.

    The resolve message goes through ``notification_service.send_alert`` as the alert did: the bell, and for a
    critical or high alert every channel that's on, each kept as having it or owed it (``BurnClearDelivery``). One
    decided again for whoever missed it (``finishes``) is the same clear: no second row or event."""
    if action.finishes:
        return await _resend_resolve(memory, action)
    await _read_open_again(memory)
    decided = worst_cleared_first([e for e in action.params.get("slos") or [action.params] if isinstance(e, dict)])
    entries = worst_cleared_first(_still_to_clear(decided, open_burn_alerts(memory)))
    action.executed_at = datetime.now(timezone.utc)
    if not entries:
        more = f" and {len(decided) - 1} more on {action.params.get('service', '')}" if len(decided) > 1 else ""
        action.status = "failed"
        action.result = (
            f"The burn rate alert for SLO {decided[0].get('slo_name', 'unknown')}{more} fired again, so this wasn't done"
        )
        await audit_logger.log_action(
            agent_id=agent_id,
            action_type=action.action_type,
            description=action.description,
            input_data=action.params,
            output_data={"result": action.result},
            status="failed",
            outcome_detail=action.result,
        )
        return action
    if entries != decided:
        action.params = {**entries[0], "slos": entries}  # its row, link and words: only what it clears
    others = f" and {len(entries) - 1} more on {action.params.get('service', '')}" if len(entries) > 1 else ""
    action.status = "executed"
    action.result = f"Burn rate alert cleared for SLO {entries[0].get('slo_name', 'unknown')}{others}"
    try:
        stored = await _stored_slos(entries)
    except Exception:
        logger.warning("Failed to read the SLOs for the cleared burn alert on %s", action.params.get("service", ""))
        stored = {}
    action.description = burn_cleared_line(entries, stored)
    await audit_logger.log_action(
        agent_id=agent_id,
        action_type=action.action_type,
        description=action.description,
        input_data=action.params,
        status="executed",
    )

    tenant_id = get_tenant_id()
    cleared_at = action.executed_at.isoformat()
    cleared: list[tuple[str, str, str]] = []
    left_open = _services_left_open(memory, entries)
    events: list[BurnCleared] = []
    for entry in entries:
        slo_id = str(entry.get("slo_id") or "")
        for one in entry.get("severities") or []:  # type: ignore[union-attr]
            if not slo_id or not isinstance(one, Mapping):
                continue
            severity, fired_at = str(one.get("severity", "")), str(one.get("fired_at", ""))
            try:
                remaining = entry.get("budget_remaining")
                data = burn_cleared_data(
                    tenant_id=tenant_id,
                    slo_id=slo_id,
                    slo_name=str(entry.get("slo_name") or ""),
                    service=str(entry.get("service") or ""),
                    operation=str(entry.get("operation") or ""),
                    slo_type=_stored_type(entry, stored),
                    severity=severity,
                    reason="slo_removed" if entry.get("reason") == "slo_removed" else "stopped_firing",
                    budget_remaining=None if remaining is None else float(remaining),  # type: ignore[arg-type]
                    fired_at=fired_at,
                    cleared_at=cleared_at,
                    ends_outage=False,
                )
            except Exception:
                logger.warning("Agent %s: no cleared event for SLO %s", agent_id, slo_id, exc_info=True)
            else:
                events.append(data)
            cleared.append((slo_id, severity, fired_at))
    # The last of this clear's events on a service it leaves with nothing open ends that outage.
    last = {data["service"]: i for i, data in enumerate(events)}
    for service, i in last.items():
        events[i]["ends_outage"] = left_open is not None and service not in left_open
    for data in events:
        await record_burn_change(agent_id, AlertChange.CLEARED, data)
        await _publish_burn_event(agent_id, EventType.SLO_BURN_CLEARED, data)
    # The stamps first: a server that stops after any of these steps must not leave a burn that comes back held back by
    # an alert whose resolve still goes. Each SLO's alerts this leaves open, and whose clear wasn't decided, keep
    # theirs: a severity can still be waiting out its own wait.
    slo_ids = {slo_id for slo_id, _, _ in cleared}
    opened = open_burn_alerts(memory)
    keep = {
        slo_id: {
            severity for severity in _undecided(opened, slo_id, lambda key: memory.get(key))
            if (slo_id, severity, str(opened[slo_id][severity].get("fired_at") or "")) not in cleared
        }
        for slo_id in slo_ids
    }
    await _give_back_alert_stamps(memory, slo_ids, keep=keep)
    # Kept before the alerts are forgotten: a server that stops in between still owes the resolve, or a channel that
    # keeps an alert open would keep it for good. Each clear's entry says whether its outage is over, so a resolve sent
    # again closes that alert, or leaves it, as the first would have.
    kept = [
        {**entry, ENDS_OUTAGE: left_open is not None and str(entry.get("service") or "") not in left_open} for entry in entries
    ]
    at = {str(entry.get("slo_id", "")): action.executed_at for entry in entries}
    delivery = BurnClearDelivery(
        memory, action, kept, lambda owed: _resolve_alert(owed, stored, at), open_key=OPEN_BURN_ALERTS, pages=await _pages_on(),
    )
    await delivery.keep()
    await _mark_clears_ran(memory, cleared, cleared_at)
    await _forget_open_burns(memory, cleared)
    await _send_resolve(action, delivery)
    return action


def _resolve_alert(
    entries: list[Entry], stored: Mapping[str, SloDefinition], cleared_at: Mapping[str, datetime],
) -> Alert:
    """A clear's resolve message about these SLOs, each cleared at its time in ``cleared_at`` by SLO id, shown in the bell as info, leading to the first one's page; and
    for a channel that keeps an alert open, a resolve where the outage is over (``_page_resolves``)."""
    at = cleared_at.get(str(entries[0].get("slo_id", ""))) or datetime.now(timezone.utc)
    title, body = burn_cleared_notice(entries, stored, at)  # type: ignore[arg-type]
    return Alert(
        subject=title, body=body, severity="info", link=_slo_page(entries[0].get("slo_id")),
        page=_page_resolves(entries, stored, at),
    )


async def _pages_on() -> frozenset[str] | None:
    """The channels that keep an alert open, as recipients. None when they can't be read: the resolve then goes to the bell
    alone, as the send reads the channels again and couldn't tell one that keeps an alert open from the others."""
    try:
        return frozenset(await notification_service.pages_on())
    except Exception as exc:
        logger.warning("Couldn't read which channels page: %s", type(exc).__name__)
        return None


async def _send_resolve(action: AgentAction, delivery: BurnClearDelivery) -> None:
    """To the bell and, for a critical or high alert, to every channel that's on (``BurnClearDelivery`` picks)."""
    try:
        await notification_service.send_alert(delivery, recipient="ops-team", event_type="slo_alert", every_channel=True)
    except Exception as exc:
        logger.warning(
            "Failed to send the cleared burn alert notification for %s: %s", action.params.get("service", ""), type(exc).__name__,
        )


async def _resend_resolve(memory: AgentMemory, action: AgentAction) -> AgentAction:
    """A clear's resolve message again, for whoever missed it (``action.finishes``): the same clear, so no second
    row or event."""
    entries = [e for e in action.params.get("slos") or [action.params] if isinstance(e, dict)]
    try:
        stored = await _stored_slos(entries)
    except Exception:
        logger.warning("Failed to read the SLOs for the cleared burn alert on %s", action.params.get("service", ""))
        stored = {}
    action.status = "executed"
    action.executed_at = datetime.now(timezone.utc)
    action.result = "Sent the resolve message again to whoever missed it"
    delivery = BurnClearDelivery(
        memory, action, entries, lambda owed: _resolve_alert(owed, stored, dict(action.finishes)),  # when each cleared
        open_key=OPEN_BURN_ALERTS, pages=await _pages_on(),
    )
    await _send_resolve(action, delivery)
    return action


@gate_only
async def execute_target_recommendation(
    agent_id: str,
    memory: AgentMemory,
    action: AgentAction,
) -> AgentAction:
    """Record and notify about an adaptive target recommendation."""
    action.status = "executed"
    action.executed_at = datetime.now(timezone.utc)
    action.result = (
        f"Target adjustment recommendation for SLO {action.params.get('slo_id', '')}: "
        f"{_format_target(action, 'old_target')} -> {_format_target(action, 'new_target')}"
    )
    await audit_logger.log_action(
        agent_id=agent_id,
        action_type=action.action_type,
        description=action.description,
        input_data=action.params,
        status="executed",
    )
    await _announce(
        agent_id,
        "target_recommendation",
        {
            "slo_id": action.params.get("slo_id", ""),
            "service": action.params.get("service", ""),
            "operation": action.params.get("operation", ""),
            "slo_type": action.params.get("slo_type", ""),
            "old_target": action.params.get("old_target"),
            "new_target": action.params.get("new_target"),
            "direction": action.params.get("direction", ""),
            "change_pct": action.params.get("change_pct", 0),
        },
    )
    # The notice's words, kept with the recommendation for the SLO page's note: None if they couldn't be made.
    title: str | None = None
    body: str | None = None
    try:
        title, body = suggestion_notice(action.params, tighter=True)
        await notification_service.send(
            channel_type="in_app",
            recipient="ops-team",
            subject=title,
            body=body,
            event_type="agent_action",
            severity="info",
            link=_slo_link(action),
        )
    except Exception:
        logger.warning(
            "Failed to send target recommendation notification for %s on %s",
            action.params.get("operation", ""),
            action.params.get("service", ""),
        )
    await _remember(
        memory,
        "recommendations",
        {
            "slo_id": action.params.get("slo_id", ""),
            "service": action.params.get("service", ""),
            "operation": action.params.get("operation", ""),
            "slo_type": action.params.get("slo_type", ""),
            "old_target": action.params.get("old_target"),
            "old_objective": action.params.get("old_objective"),
            "new_target": action.params.get("new_target"),
            "direction": action.params.get("direction", ""),
            "change_pct": action.params.get("change_pct", 0),
            "reasoning": action.params.get("reasoning", ""),
            "title": title,
            "body": body,
            "created_at": datetime.now(timezone.utc).isoformat(),
        },
        max_items=50,
    )
    return action


@gate_only
async def execute_risk_warning(
    agent_id: str,
    memory: AgentMemory,
    action: AgentAction,
) -> AgentAction:
    """Record and notify about an SLO risk warning (baseline degradation)."""
    action.status = "executed"
    action.executed_at = datetime.now(timezone.utc)
    action.result = (
        f"SLO risk warning for {action.params.get('operation', '')} "
        f"on {action.params.get('service', '')}: "
        f"baseline degraded {action.params.get('change_pct', 0)}%"
    )
    await audit_logger.log_action(
        agent_id=agent_id,
        action_type=action.action_type,
        description=action.description,
        input_data=action.params,
        status="executed",
    )
    await _announce(
        agent_id,
        "slo_risk_warning",
        {
            "slo_id": action.params.get("slo_id", ""),
            "service": action.params.get("service", ""),
            "operation": action.params.get("operation", ""),
            "slo_type": action.params.get("slo_type", ""),
            "current_target": action.params.get("current_target"),
            "suggested_target": action.params.get("suggested_target"),
            "change_pct": action.params.get("change_pct", 0),
        },
    )
    # The notice's words, kept with the warning for the SLO page's note: None if they couldn't be made.
    title: str | None = None
    body: str | None = None
    try:
        title, body = suggestion_notice(action.params, tighter=False)
        await notification_service.send(
            channel_type="in_app",
            recipient="ops-team",
            subject=title,
            body=body,
            event_type="slo_alert",
            severity="medium",
            link=_slo_link(action),
        )
    except Exception:
        logger.warning(
            "Failed to send risk warning notification for %s on %s",
            action.params.get("operation", ""),
            action.params.get("service", ""),
        )
    await _remember(
        memory,
        "recommendations",
        {
            "slo_id": action.params.get("slo_id", ""),
            "service": action.params.get("service", ""),
            "operation": action.params.get("operation", ""),
            "slo_type": action.params.get("slo_type", ""),
            "current_target": action.params.get("current_target"),
            "old_target": action.params.get("current_target"),
            "old_objective": action.params.get("current_objective"),
            "new_target": action.params.get("suggested_target"),
            "direction": "loosen",
            "change_pct": action.params.get("change_pct", 0),
            "reasoning": action.params.get("reasoning", ""),
            "title": title,
            "body": body,
            "created_at": datetime.now(timezone.utc).isoformat(),
        },
        max_items=50,
    )
    return action


@gate_only
async def execute_skipped_proposal(agent_id: str, action: AgentAction) -> AgentAction:
    """Say what wasn't proposed, on the agent's Activity and in the audit log. Nothing else happens."""
    action.status = "executed"
    action.executed_at = datetime.now(timezone.utc)
    action.result = "No SLO proposed"
    await audit_logger.log_action(
        agent_id=agent_id,
        action_type=action.action_type,
        description=action.description,
        input_data=dict(action.params),
        status="executed",
        service=str(action.params.get("service", "")) or None,
        operation=str(action.params.get("operation", "")) or None,
    )
    return action


@gate_only
async def execute_incident_budget_impact(
    agent_id: str,
    memory: AgentMemory,
    action: AgentAction,
) -> AgentAction:
    """Record incident-budget correlation."""
    action.status = "executed"
    action.executed_at = datetime.now(timezone.utc)
    action.result = (
        f"Incident-budget impact detected: incident "
        f"'{action.params.get('incident_title', '')}' impacting SLO "
        f"{action.params.get('slo_name', '')}"
    )
    await audit_logger.log_action(
        agent_id=agent_id,
        action_type=action.action_type,
        description=action.description,
        input_data=action.params,
        status="executed",
    )
    await _announce(
        agent_id,
        "budget_impact_detected",
        {
            "incident_id": action.params.get("incident_id", ""),
            "incident_title": action.params.get("incident_title", ""),
            "incident_severity": action.params.get("incident_severity", ""),
            "slo_id": action.params.get("slo_id", ""),
            "slo_name": action.params.get("slo_name", ""),
            "service": action.params.get("service", ""),
            "burn_rate_during_incident": action.params.get(
                "burn_rate_during_incident", 0
            ),
            "budget_remaining": action.params.get("budget_remaining", 0),
            "estimated_budget_consumed_pct": action.params.get(
                "estimated_budget_consumed_pct", 0
            ),
        },
    )
    await _remember(
        memory,
        "incident_correlations",
        {
            "incident_id": action.params.get("incident_id", ""),
            "incident_title": action.params.get("incident_title", ""),
            "incident_severity": action.params.get("incident_severity", ""),
            "slo_id": action.params.get("slo_id", ""),
            "slo_name": action.params.get("slo_name", ""),
            "service": action.params.get("service", ""),
            "operation": action.params.get("operation", ""),
            "burn_rate_during_incident": action.params.get(
                "burn_rate_during_incident", 0
            ),
            "budget_remaining": action.params.get("budget_remaining", 0),
            "estimated_budget_consumed_pct": action.params.get(
                "estimated_budget_consumed_pct", 0
            ),
            "detected_at": datetime.now(timezone.utc).isoformat(),
        },
        max_items=100,
    )
    return action


@gate_only
async def execute_slo_report(
    agent_id: str,
    memory: AgentMemory,
    action: AgentAction,
) -> AgentAction:
    """Store and publish an SLO compliance report."""
    report = action.params.get("report", {})
    action.status = "executed"
    action.executed_at = datetime.now(timezone.utc)
    action.result = (
        f"SLO compliance report generated: "
        f"{report.get('slos_meeting_target', 0)}/{report.get('total_slos', 0)} "
        f"meeting target"
    )

    # Store latest report and append to history
    await memory.set("latest_report", report)
    await memory.append_to_list("report_history", report, max_items=10)

    await audit_logger.log_action(
        agent_id=agent_id,
        action_type=action.action_type,
        description=action.description,
        input_data=action.params,
        output_data={"report_summary": {
            "total_slos": report.get("total_slos", 0),
            "compliance_pct": report.get("compliance_pct", 0),
            "coverage_gaps": len(report.get("coverage_gaps", [])),
        }},
        status="executed",
    )
    await _announce(
        agent_id,
        "slo_report_generated",
        {
            "total_slos": report.get("total_slos", 0),
            "slos_meeting_target": report.get("slos_meeting_target", 0),
            "compliance_pct": report.get("compliance_pct", 0),
            "top_risks_count": len(report.get("top_risks", [])),
            "coverage_gaps_count": len(report.get("coverage_gaps", [])),
            "generated_at": report.get("generated_at", ""),
        },
    )
    return action
