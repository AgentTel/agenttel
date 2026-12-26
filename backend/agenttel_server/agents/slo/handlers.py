"""SLO Agent action handlers — execute_* functions extracted from SloAgent."""

from __future__ import annotations

import asyncio
import logging
import math
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timezone

from ulid import ULID

from agenttel_server.agents.memory import AgentMemory
from agenttel_server.agents.slo.alert_delivery import BurnAlertDelivery, Entry
from agenttel_server.agents.slo.baselines import SHIFT_DAYS
from agenttel_server.agents.slo.formatting import format_error_rate, format_p99, format_slo_target
from agenttel_server.agents.slo.recheck import apply_update, still_waiting
from agenttel_server.core.audit import audit_logger
from agenttel_server.core.notifications import notification_service
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction
from agenttel_server.models.slo import (
    UNREADABLE_STATEMENT,
    ProposalRisk,
    SloDefinition,
    SloProposal,
    SloType,
    format_objective,
    slo_subject,
)
from agenttel_server.platform.gate_scope import gate_only
from agenttel_server.platform.notifications import Alert, inbox_severity
from agenttel_server.platform.slo.windows import (
    burn_or_none,
    burn_words,
    format_budget_left,
    format_burn,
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


def _target(entry: Mapping[str, object], stored: Mapping[str, SloDefinition] | None) -> str:
    """An alert's SLO's target in brackets, " (99%)" or " (99% under 250 ms)", from its entry, else from the SLO
    (``stored``); "" when neither has one that reads as a target."""
    slo = _stored(entry, stored)
    statement = entry.get("statement_short") or (slo.statement_short if slo else None)
    return f" ({statement})" if statement and statement != UNREADABLE_STATEMENT else ""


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


def burn_alert_notice(
    entries: Sequence[Mapping[str, object]], severity: str, stored: Mapping[str, SloDefinition] | None = None,
) -> tuple[str, str]:
    """A burn-rate alert's title and body, from the SLOs that fired on one service, the worst first: its
    figures, then the others by name. Under a title that counts them, the body names the worst.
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
    return title, body + _also_burning(entries, stored)


def burn_alert_line(
    entries: Sequence[Mapping[str, object]], severity: str, stored: Mapping[str, SloDefinition] | None = None,
) -> str:
    """A burn-rate alert's description, its line in the activity on Home and on the service page: the body
    naming its worst SLO, however many fired, since the line has no title. "POST /pay availability (99.9%) is
    burning at 15× over the last hour, with 62.0% of its budget left. Severity: critical." """
    worst = entries[0]
    line = ALERT_NAMED.format(name=_named_with_target(worst, stored), **_figures(worst, severity))
    return line + _also_burning(entries, stored)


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


def _burn_alert(entries: list[Entry], stored: Mapping[str, SloDefinition]) -> Alert:
    """A burn alert's notice about these SLOs, as bad as the worst of them, leading to its page."""
    severity = str(entries[0].get("severity", "medium"))
    title, body = burn_alert_notice(entries, severity, stored)
    return Alert(subject=title, body=body, severity=inbox_severity(severity), link=_slo_page(entries[0].get("slo_id")))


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
    delivery = BurnAlertDelivery(memory, action, entries, lambda owed: _burn_alert(owed, stored))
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
            await _record_burn_alert(agent_id, action, entries, stored)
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
    agent_id: str, action: AgentAction, entries: Sequence[Mapping[str, object]], stored: Mapping[str, SloDefinition],
) -> None:
    """A new alert's result, audit row and events."""
    severity = str(action.params.get("severity", "medium"))
    # The last hour's burn; None without requests in it, though a longer window can still fire.
    burn_rate = burn_or_none(action.params.get("burn_rate"))
    others = f" and {len(entries) - 1} more on {action.params.get('service', '')}" if len(entries) > 1 else ""
    action.status = "executed"
    action.executed_at = datetime.now(timezone.utc)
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
