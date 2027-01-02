"""How the audit log reads: a plain verb for each action, who did it, and what's routine.

    action_type ──▶ ACTION_LABELS ──▶ "Raised a burn-rate alert"
                    (not in the map) ─▶ its words: "rotate_keys" → "Rotate keys"
                    a latency wait ──▶ "Waiting to propose a latency SLO" (audit_facts.is_latency_wait:
                    a skipped proposal waiting for hours with requests), done or only recorded
                    an availability wait ─▶ "Waiting to propose an availability SLO" (is_availability_wait:
                    one waiting for its sample to settle a target), the same way
    outcome skipped ─▶ would_have_label ─▶ "Would have raised a burn-rate alert"
                    (an agent set to record-only only recorded it; not a latency wait, which
                    isn't gated by policy, so it reads the same under every policy)
    one row ──────▶ entry_label: done, asked, approved, rejected or tried (failed, or refused
                    by policy), from PLAIN_FORMS ("Asked to lift a freeze", "Tried to lift a freeze")
    action_type ──▶ ROUTINE_ACTIONS ─▶ hidden from the audit log unless asked for
    actor ────────▶ an agent's display name from its metadata ("SLO Agent" → "SLO agent"),
                    or a person's username; an approval stored as the agent's reads its approver

ACTION_LABELS covers every action type the core agents and the API record
(tests/test_audit_log.py checks the source for new ones), each a past tense that
would_have_label can turn into "Would have …". PLAIN_FORMS gives each label the
action written out plainly ("Lifted a freeze" → "lift a freeze"), for the rows that
say it was asked, decided or tried rather than done. A plugin agent adds labels and
plain forms for its own action types, and says which are routine, with
register_action_labels() from its register(ctx).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from agenttel_server.models.audit import ActorKind, AuditEntry
from agenttel_server.platform.audit_facts import (
    LEGACY_PERSON_AGENT_ID,
    is_availability_wait,
    is_decision,
    is_latency_wait,
)

ACTION_LABELS: dict[str, str] = {
    # SLO agent
    "propose_slo": "Proposed an SLO",
    "skip_slo_proposal": "Skipped proposing an SLO",
    "close_freeze_request": "Closed a freeze request",
    "create_slo": "Created an SLO",
    "adjust_slo_target": "Changed an SLO target",
    "burn_rate_alert": "Raised a burn-rate alert",
    "burn_rate_alert_cleared": "Cleared a burn-rate alert",
    "slo_risk_warning": "Warned that an SLO is at risk",
    "recommend_target_adjustment": "Recommended a new SLO target",
    "incident_budget_impact": "Measured an incident's budget impact",
    "generate_slo_report": "Wrote the SLO report",
    "recheck_slo_proposals": "Re-checked SLO proposals",
    # Error Budget agent
    "budget_warning": "Raised a budget warning",
    "enforce_deployment_freeze": "Recorded a freeze",
    "enforce_deploy_freeze": "Recorded a freeze",  # rows from before the tool raised the name above
    "lift_deployment_freeze": "Lifted a freeze",
    "lift_deploy_freeze": "Lifted a freeze",
    "close_lift_request": "Closed a request to lift a freeze",
    "override_deployment_freeze": "Overrode a freeze",
    "recommend_budget_reallocation": "Recommended moving error budget",
    "generate_budget_report": "Wrote the budget report",
    # Custom agents (their rules name one of these)
    "custom_alert": "Raised an alert",
    "alert_oncall": "Alerted on-call",
    # People, through the API
    "slo_target_edited": "Changed an SLO target",
    "slo_removed": "Removed an SLO",
    "correction_window_created": "Added a correction window",
    "correction_window_removed": "Removed a correction",
    "accept_slo_proposal": "Accepted an SLO proposal",
    "dismiss_slo_proposal": "Dismissed an SLO proposal",
    "snooze_slo_proposal": "Snoozed an SLO proposal",
    "restore_slo_proposal": "Brought back an SLO proposal",
    "update_agent_settings": "Changed an agent's settings",
    "add_notification_channel": "Added a notification channel",
    "change_notification_channel": "Changed a notification channel",
    "remove_notification_channel": "Removed a notification channel",
    "test_notification_channel": "Tested a notification channel",
    # The platform
    "cardinality_warning": "Warned about too many operations",
    "approval_outcome_unknown": "Marked an approved action's outcome unknown",
    # A tool of an external MCP server, called through POST /mcp
    "call_external_tool": "Called an external tool",
    "close_external_call": "Closed a request to call an external tool",
}

# A skipped latency proposal that waits for hours with requests (audit_facts.is_latency_wait), done or only
# recorded under record-only: a wait isn't gated by policy, so it reads the same under every policy. Asked or
# tried, it reads as the skip it's recorded as.
LATENCY_WAIT_LABEL = "Waiting to propose a latency SLO"
# The same for an availability proposal waiting for its sample to settle a target (audit_facts.is_availability_wait).
AVAILABILITY_WAIT_LABEL = "Waiting to propose an availability SLO"

# Each label's action written out plainly, never derived from the label: a row that says it
# was asked, decided or tried reads "Asked to lift a freeze", "Tried to lift a freeze".
PLAIN_FORMS: dict[str, str] = {
    # SLO agent
    "propose_slo": "propose an SLO",
    "skip_slo_proposal": "skip proposing an SLO",
    "close_freeze_request": "close a freeze request",
    "create_slo": "create an SLO",
    "adjust_slo_target": "change an SLO target",
    "burn_rate_alert": "raise a burn-rate alert",
    "burn_rate_alert_cleared": "clear a burn-rate alert",
    "slo_risk_warning": "warn that an SLO is at risk",
    "recommend_target_adjustment": "recommend a new SLO target",
    "incident_budget_impact": "measure an incident's budget impact",
    "generate_slo_report": "write the SLO report",
    "recheck_slo_proposals": "re-check SLO proposals",
    # Error Budget agent
    "budget_warning": "raise a budget warning",
    "enforce_deployment_freeze": "record a freeze",
    "enforce_deploy_freeze": "record a freeze",
    "lift_deployment_freeze": "lift a freeze",
    "lift_deploy_freeze": "lift a freeze",
    "close_lift_request": "close a request to lift a freeze",
    "override_deployment_freeze": "override a freeze",
    "recommend_budget_reallocation": "recommend moving error budget",
    "generate_budget_report": "write the budget report",
    # Custom agents
    "custom_alert": "raise an alert",
    "alert_oncall": "alert on-call",
    # People, through the API
    "slo_target_edited": "change an SLO target",
    "slo_removed": "remove an SLO",
    "correction_window_created": "add a correction window",
    "correction_window_removed": "remove a correction",
    "accept_slo_proposal": "accept an SLO proposal",
    "dismiss_slo_proposal": "dismiss an SLO proposal",
    "snooze_slo_proposal": "snooze an SLO proposal",
    "restore_slo_proposal": "bring back an SLO proposal",
    "update_agent_settings": "change an agent's settings",
    "add_notification_channel": "add a notification channel",
    "change_notification_channel": "change a notification channel",
    "remove_notification_channel": "remove a notification channel",
    "test_notification_channel": "test a notification channel",
    # The platform
    "cardinality_warning": "warn about too many operations",
    "approval_outcome_unknown": "mark an approved action's outcome unknown",
    "call_external_tool": "call an external tool",
    "close_external_call": "close a request to call an external tool",
}

# Periodic reports, proposal re-checks and other bookkeeping: the audit log hides
# these unless include_routine is set, so decisions and changes stand out.
ROUTINE_ACTIONS: frozenset[str] = frozenset({
    "generate_slo_report",
    "generate_budget_report",
    "recheck_slo_proposals",
})

# Writers that aren't registered agents.
SYSTEM_ACTOR_LABELS: dict[str, str] = {
    "platform-telemetry": "AgentTel",
}
# A person whose name wasn't recorded (rows from before the API recorded it).
UNKNOWN_PERSON_LABEL = "Someone"

_plugin_labels: dict[str, str] = {}
_plugin_plain: dict[str, str] = {}
_plugin_routine: set[str] = set()


def register_action_labels(
    labels: Mapping[str, str],
    *,
    plain: Mapping[str, str] | None = None,
    routine: Iterable[str] = (),
) -> None:
    """Add plain-verb labels for a plugin agent's action types, with each one's plain form
    (``plain``: "Opened a ticket" → "open a ticket"), and mark its routine ones.

    The core's own labels win: a plugin can't rename a core action. A label given no plain
    form reads, when asked, decided or tried, as an action nobody labelled does.
    """
    for action_type, label in labels.items():
        if action_type not in ACTION_LABELS:
            _plugin_labels[action_type] = label
    for action_type, words in (plain or {}).items():
        if action_type not in PLAIN_FORMS:
            _plugin_plain[action_type] = words
    _plugin_routine.update(routine)


def plain_form(action_type: str) -> str | None:
    """The action written out plainly ("lift a freeze"); None for one nobody gave one."""
    return PLAIN_FORMS.get(action_type) or _plugin_plain.get(action_type)


def action_label(action_type: str) -> str:
    """The plain verb for an action type; its words, for one nobody labelled."""
    label = ACTION_LABELS.get(action_type) or _plugin_labels.get(action_type)
    if label:
        return label
    words = _type_words(action_type)
    return words[:1].upper() + words[1:] if words else "Did something"


def _type_words(action_type: str) -> str:
    return action_type.replace("-", " ").replace("_", " ").strip()


def _with_plain_form(lead: str, action_type: str) -> str:
    """``lead`` and the action's plain form: "Tried to lift a freeze". One with no plain form
    reads its own words after a colon, as "Would have: rotate keys" does: "Tried to: rotate keys"."""
    words = plain_form(action_type)
    if words:
        return f"{lead} {words}"
    own = _type_words(action_type)
    return f"{lead}: {own[:1].lower()}{own[1:]}" if own else f"{lead} do something"


# Past tenses whose participle differs ("Wrote the SLO report" → "Would have written …").
_PARTICIPLES: dict[str, str] = {
    "did": "done",
    "wrote": "written",
    "overrode": "overridden",
    "ran": "run",
    "sent": "sent",
    "made": "made",
    "took": "taken",
    "gave": "given",
    "froze": "frozen",
    "began": "begun",
    "chose": "chosen",
    "saw": "seen",
    "set": "set",
    "shut": "shut",
    "found": "found",
    "kept": "kept",
    "left": "left",
    "brought": "brought",
}


def would_have_label(label: str) -> str:
    """How the audit log reads an action an agent only recorded (its policy is
    record-only): "Raised a budget warning" → "Would have raised a budget warning".

    A label that doesn't start with a past tense (an unlabelled type's words, such as
    "Rotate keys") reads "Would have: rotate keys".
    """
    verb, _, rest = label.strip().partition(" ")
    lower = verb.lower()
    participle = _PARTICIPLES.get(lower) or (lower if lower.endswith("ed") else None)
    if participle is None:
        return f"Would have: {label[:1].lower()}{label[1:]}" if label else "Would have done something"
    return f"Would have {participle} {rest}".rstrip()


def action_label_for(
    action_type: str, outcome: str | None, *, latency_wait: bool = False, availability_wait: bool = False,
) -> str:
    """The plain verb for actions of a type as they ended, as GET /api/audit/summary groups
    them: "Asked to …" while waiting on a person (it asked, it didn't do), "Would have …"
    when only recorded, else the label: one group counts the ones done, failed and refused.
    ``latency_wait``, ``availability_wait``: the rows are waits of that type (audit_facts.is_latency_wait,
    is_availability_wait), counted apart, under one label whether done or only recorded: a wait isn't
    gated by policy."""
    if outcome == "pending":
        return _with_plain_form("Asked to", action_type)
    if latency_wait:
        return LATENCY_WAIT_LABEL
    if availability_wait:
        return AVAILABILITY_WAIT_LABEL
    label = action_label(action_type)
    return would_have_label(label) if outcome == "skipped" else label


def entry_label(entry: AuditEntry) -> str:
    """What one row of the audit log (and an agent's Activity) says happened:

        only recorded (record-only) ────▶ "Would have lifted a freeze"
        a latency wait only recorded ───▶ "Waiting to propose a latency SLO" (not gated by policy)
        an availability wait, the same ─▶ "Waiting to propose an availability SLO"
        a person's approval ────────────▶ "Approved a request to lift a freeze"
        a person's rejection ───────────▶ "Rejected a request to lift a freeze"
        waiting on a person ────────────▶ "Asked to lift a freeze"
        failed, or ran and did nothing ─▶ "Tried to lift a freeze" (outcome_detail says which)
        refused by policy ──────────────▶ "Tried to lift a freeze" ("Denied by policy")
        done ───────────────────────────▶ "Lifted a freeze"
        a latency wait, done ───────────▶ "Waiting to propose a latency SLO"
        an availability wait, done ─────▶ "Waiting to propose an availability SLO"
    """
    if entry.outcome == "skipped":
        if (wait := _wait_label(entry)) is not None:
            return wait
        return would_have_label(action_label(entry.action_type))
    if is_decision(entry.status, entry.output_data):
        approved = entry.status.strip().lower() == "approved"
        return _with_plain_form("Approved a request to" if approved else "Rejected a request to", entry.action_type)
    if entry.outcome == "pending":
        return _with_plain_form("Asked to", entry.action_type)
    if entry.outcome in ("failed", "denied"):
        return _with_plain_form("Tried to", entry.action_type)
    return _wait_label(entry) or action_label(entry.action_type)


def _wait_label(entry: AuditEntry) -> str | None:
    """A wait's label, of either type; None for any other row."""
    if is_latency_wait(entry.action_type, entry.input_data):
        return LATENCY_WAIT_LABEL
    if is_availability_wait(entry.action_type, entry.input_data):
        return AVAILABILITY_WAIT_LABEL
    return None


def is_routine(action_type: str) -> bool:
    return action_type in ROUTINE_ACTIONS or action_type in _plugin_routine


def routine_action_types() -> frozenset[str]:
    return ROUTINE_ACTIONS | frozenset(_plugin_routine)


def agent_display_name(name: str) -> str:
    """An agent's name as the audit log shows it: "SLO Agent" → "SLO agent"."""
    head, sep, last = name.strip().rpartition(" ")
    if sep and last == "Agent":
        return f"{head} agent"
    return name.strip()


def who_acted(entry: AuditEntry) -> tuple[ActorKind | None, str]:
    """Who acted, as (actor_kind, actor): as stored, except on a person's approval stored as the
    agent's, before a decision row was the person's own. Its approver acted, and its row stays as
    it was stored. A rejection stored then names nobody but in its outcome, and stays the agent's."""
    if entry.actor_kind != "person" and entry.approved_by and is_decision(entry.status, entry.output_data):
        return "person", entry.approved_by
    return entry.actor_kind, entry.actor or entry.agent_id


def actor_label(entry: AuditEntry, agent_names: Mapping[str, str]) -> str:
    """Who did it: a person's username, or the agent's display name from its metadata.

    ``agent_names`` maps the registered agents' ids to their names. An agent that
    isn't registered any more reads as its id's words ("billing-agent" →
    "Billing agent").
    """
    return label_for_actor(*who_acted(entry), agent_names)


def label_for_actor(actor_kind: str | None, actor: str, agent_names: Mapping[str, str]) -> str:
    """``actor_label`` for an actor given by kind and id (a person's username, or an agent id)."""
    if actor_kind == "person":
        return UNKNOWN_PERSON_LABEL if actor == LEGACY_PERSON_AGENT_ID else actor
    if actor in agent_names:
        return agent_display_name(agent_names[actor])
    if actor in SYSTEM_ACTOR_LABELS:
        return SYSTEM_ACTOR_LABELS[actor]
    words = actor.removesuffix("-agent").replace("-", " ").replace("_", " ").strip()
    if not words:
        return actor
    return f"{words[:1].upper()}{words[1:]} agent"


def audit_view(entry: AuditEntry, agent_names: Mapping[str, str]) -> dict[str, object]:
    """An entry as GET /api/audit returns it: every stored field, plus the labels; who acted as
    ``who_acted`` reads it."""
    view = entry.model_dump()
    actor_kind, actor = who_acted(entry)
    view.update(
        actor_kind=actor_kind,
        actor=actor,
        actor_label=label_for_actor(actor_kind, actor, agent_names),
        action_label=entry_label(entry),
        routine=is_routine(entry.action_type),
    )
    return view
