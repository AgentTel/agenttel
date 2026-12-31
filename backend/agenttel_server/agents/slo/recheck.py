"""The SLO agent's daily re-check of the proposals waiting on a person.

    pending, last checked (or made) ≥ 24 h ago ──┐
    pending availability, under 24 h of data, ───┤
      its target not a person's, last checked    │
      ≥ 1 h ago (``recheck_every``), whatever    │
      the target rests on                        │
    pending, brought back by a person since ─────┤
    snoozed, and snoozed_until has passed ───────┴──▶ today's data: the agent's own target, worked out
        │                                              by the same heuristics as a new proposal's
        ├─ a target the agent worked out ──▶ today's: proposed_target, headroom_pct, reasoning;
        │    previous_target = the old target when it moved more than 5 %, else cleared
        ├─ a target the model proposed (``agent_target``, the agent's own when the card was made)
        │    ├─ the agent's own hasn't moved more than 5 %, and the rules a new card's target
        │    │    meets still let it stand (``stands``) ──▶ kept, with its reasoning: nothing in
        │    │    the data is new, so only the evidence is refreshed
        │    └─ otherwise the data moved ──▶ today's, as above, and agent_target cleared
        ├─ observed_baseline, data_hours, provisional (under 24 h, and no baseline; a re-check never sets it), met_pct, risk
        ├─ the observed share over the baseline, and the window it read
        ├─ rechecked_at = now, on every re-check
        └─ a snoozed proposal comes back as pending (decided_by "agent", decided_at = now)
    an availability card whose operation serves but gets no target from today's metrics (as when
      it fails 10% or more) ──▶ the same timetable; its target kept, and only the evidence refreshed:
        observed_baseline and headroom_pct from today's normal, the share, its window, the hours,
        provisional, risk, the note on what the target leaves, rechecked_at; and back from an ended
        snooze. With no share from the store, nothing changes, and it's looked for again an hour later
    rejected ("Never") ──▶ never re-checked, never proposed again
    target a person edited (PATCH) ──▶ kept: only the evidence is refreshed
    what's due reads the store only if it can use the answer (``wants_baseline``)
        no target from today's metrics, and a figure already ──▶ nothing to do, nothing read,
          unless it's an availability card on an operation still serving (above)
        no figure, and the store had nothing for it last time ──▶ looked for hourly
        the daily check, with a target from today's metrics ───▶ always

Before, a pending proposal was never looked at again: one made from 3 hours of
data still said "under 24 hours of data" five days later.

``recheck_update`` is pure: decide() computes the update from this run's data,
and the handler applies it if the proposal is still waiting (``apply_update``: a
snooze a person ended meanwhile stays their decision).

The API gives each proposal's cadence as ``recheck_every``, "hourly" or "daily"
(``recheck_cadence``), so a card says what this module does rather than work it out.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta

from agenttel_server.agents.slo.formatting import tidy_numbers
from agenttel_server.agents.slo.sample import strip_provisional
from agenttel_server.models.explanation import WordedBy
from agenttel_server.models.slo import (
    AGENT_DECIDER,
    RecheckCadence,
    SloProposal,
    SloType,
    slo_objective,
)
from agenttel_server.models.telemetry_store import SliBucket
from agenttel_server.platform.slo.proposals import (
    FULL_DAY_HOURS,
    availability_note,
    enough_to_judge,
    headroom_pct,
    met_pct,
    observed_share,
    risk_of,
    strip_floor_note,
    target_moved,
    without_verdict,
)
from agenttel_server.platform.slo.proposals import data_hours as calculate_data_hours
from agenttel_server.platform.slo.reads import BASELINE_DAYS

RECHECK_EVERY = timedelta(hours=24)
# How often a pending availability card on under a day of data is re-checked, its target not a person's,
# whatever the target rests on. One resting on its sample (sample.py), which grows by the hour, should
# give a person accepting it on day one what the sample supports by then, not what it supported when the
# card was made. One on a baseline gets its evidence refreshed, and a target the model proposed is kept
# until the data move (``recheck_update``).
SAMPLE_RECHECK_EVERY = timedelta(hours=1)
# How soon a card the store had nothing for is looked for again. Reads are the cost: at 30 s a cycle,
# every cycle is 2,880 a day for each tenant, each over 14 days, for cards with nothing to fill in.
LOOK_FOR_COUNTS_EVERY = timedelta(hours=1)
# Old reasoning with a sub-millisecond target printed as 0 ms, which says nothing true.
_ZERO_TARGET = re.compile(r"Latency target 0 ?ms [^.]*(?:\.\d+[^.]*)*\.\s*")


def missing_share(proposal: SloProposal) -> bool:
    """A pending proposal with no observed share, its target the agent's: made under an older
    rule, or when the store couldn't answer. Until it's checked, a latency card has no figure and an
    availability card reads by the rule for when there are no counts."""
    return proposal.status == "pending" and proposal.observed_share is None and not proposal.target_edited


def recheck_due(proposal: SloProposal, now: datetime, every: timedelta = RECHECK_EVERY) -> bool:
    """Pending and unchecked for ``every``, or brought back (POST .../restore) since its
    last check; or snoozed until a time that has passed. Without a share (``missing_share``), at
    once: the first run after an upgrade fills them."""
    if missing_share(proposal):
        return True
    return recheck_timed(proposal, now, every)


def recheck_every(proposal: SloProposal, every: timedelta = RECHECK_EVERY) -> timedelta:
    """How long a pending proposal waits between checks: ``every`` (a day), or at most
    SAMPLE_RECHECK_EVERY for an availability card on under a day of data whose target no person set."""
    if proposal.slo_type == SloType.AVAILABILITY and proposal.data_hours < FULL_DAY_HOURS and not proposal.target_edited:
        return min(every, SAMPLE_RECHECK_EVERY)
    return every


def recheck_cadence(proposal: SloProposal) -> RecheckCadence:
    """How often the agent re-checks a waiting proposal, as the API gives it (a proposal's
    ``recheck_every``): hourly when ``recheck_every`` gives SAMPLE_RECHECK_EVERY, else daily. A screen
    says it as given and works out nothing itself. At the default day: a ``proposal_recheck_hours`` in
    the agent's params isn't read here."""
    return RecheckCadence.HOURLY if recheck_every(proposal) <= SAMPLE_RECHECK_EVERY else RecheckCadence.DAILY


def recheck_timed(proposal: SloProposal, now: datetime, every: timedelta = RECHECK_EVERY) -> bool:
    """``recheck_due``, leaving out a missing share."""
    if proposal.status == "pending":
        last_checked = proposal.rechecked_at or proposal.created_at
        # A restore sets decided_at; the re-check bringing a snooze back sets it to rechecked_at.
        if proposal.decided_at is not None and proposal.decided_at > last_checked:
            return True
        return last_checked <= now - recheck_every(proposal, every)
    if proposal.status == "snoozed":
        return proposal.snoozed_until is not None and proposal.snoozed_until <= now
    return False


def wants_baseline(
    proposal: SloProposal, has_fresh_target: bool, looked_at: datetime | None, now: datetime, every: timedelta = RECHECK_EVERY,
    *, untargeted: bool = False,
) -> bool:
    """Whether a due proposal can use this run's baseline read. ``has_fresh_target``: today's metrics
    give a target for it. ``untargeted``: they give none (as when it fails 10% or more), but it's an
    availability card on an operation still serving, whose evidence is refreshed all the same (``recheck_update`` with ``keep_target``).
    ``looked_at``: when the store last answered with nothing for it."""
    if untargeted:
        # Due on the usual timetable; a store that had nothing for it is asked again an hour later.
        return looked_at is None or now - looked_at >= LOOK_FOR_COUNTS_EVERY
    if not missing_share(proposal):
        return has_fresh_target  # with no new target, only a card with no figure gets anything
    if has_fresh_target and recheck_timed(proposal, now, every):
        return True
    return looked_at is None or now - looked_at >= LOOK_FOR_COUNTS_EVERY


def still_waiting(proposal: SloProposal, now: datetime) -> bool:
    """When the handler applies a re-check: nobody accepted or dismissed it meanwhile."""
    return proposal.status == "pending" or (
        proposal.status == "snoozed" and proposal.snoozed_until is not None and proposal.snoozed_until <= now
    )


def recheck_update(
    proposal: SloProposal,
    fresh: Mapping[str, object],
    history: Iterable[Mapping[str, object]],
    data_hours: float,
    provisional: bool,
    now: datetime,
    window: SliBucket | None = None,
    *,
    stands: bool = True,
    keep_target: bool = False,
) -> dict[str, object]:
    """The fields a re-check sets on ``proposal`` (JSON-shaped, for the action's params).

    ``fresh`` is the proposal today's data gives for the same operation and
    type (``target``, ``baseline``, ``headroom_pct``, ``reasoning``), its threshold floor
    already applied; ``history`` the operation's hourly readings for the backtest, ``window``
    its one bucket over the same baseline for the observed share (``reads.baseline_windows`` for
    latency, ``reads.baseline_counts`` for availability).

    A target a person set is kept. So is one the model proposed while ``fresh``'s target, the agent's
    own today, hasn't moved more than 5 % (``target_moved``) from the agent's own when the card was made
    (``agent_target``), and the rules every new card's target meets would leave it as it is on today's
    data (``stands``: ``SloAgent._still_stands``): with nothing new in the data, the agent's rules and
    the model's give two answers to one question, and a card a person may be weighing doesn't swap one
    for the other. A kept availability target says what it leaves today, as the agent's own does. Once
    either has changed, the data have moved, and the card takes ``fresh`` as any other does.

    ``keep_target``: today's metrics give no target of the agent's own for an availability card on an
    operation still serving (as when it fails 10% or more), so ``fresh`` holds the card's target and today's normal as its
    ``baseline``. The target is kept, as a person's is, and the evidence refreshed.
    """
    slo_type = proposal.slo_type
    baseline = float(fresh["baseline"])  # type: ignore[arg-type]
    held = (
        proposal.agent_target is not None and stands
        and not target_moved(slo_type, proposal.agent_target, float(fresh["target"]))  # type: ignore[arg-type]
    )
    if proposal.target_edited or held or keep_target:
        # A person chose this target, or the model did and the data haven't moved: keep it, and say how
        # it fares on today's data.
        target = proposal.proposed_target
        reasoning = tidy_numbers(without_verdict(strip_floor_note(strip_provisional(proposal.reasoning))))
        if not proposal.target_edited and slo_type == SloType.AVAILABILITY:
            # The model's, as it was made: what it leaves now, in place of what it left then.
            reasoning = f"{reasoning} {availability_note(target, baseline, window, now) or ''}".strip()
        update: dict[str, object] = {
            "headroom_pct": headroom_pct(slo_type, baseline, target),
            "reasoning": reasoning,
            "previous_target": None,
        }
    else:
        target = float(fresh["target"])  # type: ignore[arg-type]
        moved = target_moved(slo_type, proposal.proposed_target, target)
        update = {
            "proposed_target": target,
            "headroom_pct": float(fresh.get("headroom_pct", 0.0)),  # type: ignore[arg-type]
            "reasoning": tidy_numbers(strip_provisional(str(fresh.get("reasoning", "")))),
            "previous_target": proposal.proposed_target if moved else None,
            # The card's target is the agent's own from here, and so are its words.
            **({"agent_target": None} if proposal.agent_target is not None else {}),
            "worded_by": WordedBy.RULES,
        }
    met = met_pct(history, slo_type, target)
    share = observed_share(slo_type, target, window)
    objective = slo_objective(slo_type, target, proposal.latency_objective)
    risk = risk_of(slo_type, objective, baseline, share, met, data_hours, enough_requests=enough_to_judge(window, objective))
    update.update({
        "observed_baseline": round(baseline, 6),  # the chip above has read it whole
        "data_hours": data_hours,
        # A re-check never makes a card provisional, whatever today's entry says: a card made on a baseline
        # (the server's or the SDK's) never has the flag, and one that loses it doesn't get it back. Its
        # risk still follows the risk rules
        "provisional": proposal.provisional and provisional,
        "met_pct": met,
        "observed_share": share,
        "observed_share_from": window.start.isoformat() if window is not None and share is not None else None,
        "observed_share_days": BASELINE_DAYS if share is not None else None,
        "risk": risk.value,
        "reasoning": without_verdict(str(update["reasoning"]), risk),
        "rechecked_at": now.isoformat(),
    })
    if proposal.status == "snoozed":
        # The agent changed its status: History says so, and when.
        update.update({
            "status": "pending", "snoozed_until": None,
            "decided_by": AGENT_DECIDER, "decided_at": now.isoformat(),
        })
    return update


def evidence_update(proposal: SloProposal, window: SliBucket | None, now: datetime) -> dict[str, object]:
    """A re-check with nothing new to propose, for a card with no share yet: no traffic in today's
    metrics, an operation that stopped serving, or for latency no target from them (an availability
    card on an operation still serving takes ``recheck_update`` with ``keep_target`` instead). The
    target and baseline stay; the share, the hours behind it and the risk come from the store's
    own history, so a card made before shares has a figure. A number an older agent wrote raw goes,
    and an availability card's note says what the share leaves, not what the normal rate does."""
    share = observed_share(proposal.slo_type, proposal.proposed_target, window)
    hours = calculate_data_hours(window.start, now) if window is not None else proposal.data_hours
    objective = slo_objective(proposal.slo_type, proposal.proposed_target, proposal.latency_objective)
    risk = risk_of(
        proposal.slo_type, objective, proposal.observed_baseline, share, proposal.met_pct, hours,
        enough_requests=enough_to_judge(window, objective),
    )
    reasoning = tidy_numbers(_ZERO_TARGET.sub("", strip_provisional(proposal.reasoning))).strip()
    if proposal.slo_type == SloType.AVAILABILITY and share is not None:
        note = availability_note(proposal.proposed_target, proposal.observed_baseline, window, now)
        reasoning = f"{without_verdict(strip_floor_note(reasoning))} {note or ''}".strip()
    return {
        "reasoning": without_verdict(reasoning, risk),
        "data_hours": hours,
        # A re-check never makes a card provisional (as above); at 24 h it clears the flag
        "provisional": proposal.provisional and hours < FULL_DAY_HOURS,
        "observed_share": share,
        "observed_share_from": window.start.isoformat() if window is not None and share is not None else None,
        "observed_share_days": BASELINE_DAYS if share is not None else None,
        "risk": risk.value,
        "rechecked_at": now.isoformat(),
    }


# What a re-check of a snoozed proposal changes besides the evidence: its status, and who
# decided that and when.
STATUS_FIELDS = ("status", "snoozed_until", "decided_by", "decided_at")


def apply_update(proposal: SloProposal, update: Mapping[str, object], now: datetime) -> SloProposal:
    """``proposal`` (as stored now) with a re-check's ``update`` applied (validated, so
    ISO times parse).

    The update was computed from the proposal as decide() read it. It brings the
    proposal back from a snooze only if the stored one is still snoozed and that
    snooze has ended; if a person brought it back since (POST .../restore), the status
    and who decided it stay theirs, and only the evidence is refreshed.
    """
    if not (proposal.status == "snoozed" and proposal.snoozed_until is not None and proposal.snoozed_until <= now):
        update = {key: value for key, value in update.items() if key not in STATUS_FIELDS}
    # agent_target isn't in a dump (the proposals API doesn't serve it): an update that says nothing of it keeps it.
    return SloProposal.model_validate({**proposal.model_dump(), "agent_target": proposal.agent_target, **update})
