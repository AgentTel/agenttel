"""A latency target is held to a cap at twice the normal p99, so it needs a normal p99 first.

    an operation's hourly p99s (14 days), and a known baseline (the SLI's week, or the SDK's)
        ├─ a baseline ──────────▶ normal_p99 ──▶ the cap, as before
        ├─ 5 hourly p99s ───────▶ normal_p99 ──▶ the cap, as before
        └─ neither ─────────────▶ no latency proposal yet, none asked of an LLM,
                                    and why (skip_slo_proposal, a week apart);
                                    availability by its own rule. A waiting
                                    card isn't re-targeted.

A median of a few hours is a slow start's as easily as the operation's normal. 1,000 requests an hour
at 100 ms with the first hour at 600 ms, first looked at 1 or 2 hours in: the cap was about 1,200 or
700 ms, and a 648 ms card went through, provisional, 6.5 times what the operation takes, the
heuristics' or an LLM's. A slow first 60 minutes from :30 is two hourly readings, all of one and half
of the next, so 3 or 4 readings could have a slow median too. It touches at most 2 clock hours, so it
can't be the median of 5: that's 100 ms, and the cap 200 ms, which leaves nothing while the slow start
is 1% or more of the requests: no card, and why. Every hour with a p99 counts, a first that's part of
one and an hour days before too. A healthy operation waits the same hours.

Traffic written with ``_first_hours`` lands mid-hour, an hour apart, so each hour is one hourly reading;
``_readings`` writes each reading at minute 30 of its clock hour.

With no baseline an availability card rests on the sample, and waits until it says whether this
critical-tier operation is at 99.9% (test_slo_proposal_sample_bound.py): from 5 readings, 5,000
requests with none failed (4,512 decide it), at what they support, ``_AVAILABILITY_FROM``.
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

import pytest
from ulid import ULID

from agenttel_server.agents.slo import agent as slo_agent_module
from agenttel_server.agents.slo.agent import _waiting_entry
from agenttel_server.agents.slo.handlers import execute_skipped_proposal
from agenttel_server.agents.slo.prompts import SLO_BUDGET_ANALYSIS_PROMPT
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction, AgentConfig
from agenttel_server.models.audit import AuditQuery
from agenttel_server.models.slo import SloProposal, SloType
from agenttel_server.models.telemetry_store import OperationKey
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.gate_scope import in_the_gate
from agenttel_server.platform.slo import reads
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.base import TelemetryStoreUnavailableError
from agenttel_server.platform.telemetry_store.memory import MemoryTelemetryStore
from tests.sli_traffic import OPERATION, SERVICE, seed_operation
from tests.test_slo_entry_rule_readers import _analysis, _hourly, _span
from tests.test_slo_proposal_per_type import _AVAILABILITY, _ago, _cycles, _pending_types, _says

# What the agent says while it waits: the skip's reason, after "No latency SLO proposed for … on …: " in
# its description. One line, whatever the readings: a reading is a clock hour with requests, so a
# count would overstate a start's minutes, and its forms at 0 and 1 wouldn't read as the others do.
WAIT = (
    "it has too few hours with requests to tell its normal p99 from a slow start. "
    "It'll be looked at again once it has 5 hours with requests in the last 14 days."
)
HOUR = timedelta(hours=1)
_LLM_648 = {
    "service": SERVICE, "operation": OPERATION, "type": "latency", "target": 648.0, "baseline": 602.0, "headroom_pct": 7.6,
    "reasoning": "From the LLM",
}
# What the sketch pipeline would have: 100 ms now, and enough spans in 5 minutes to propose.
_CURRENT = {"computed_latency_p99_ms": 100.0, "computed_span_count": 6000.0}
# The heuristics' availability target from 1,000 clean requests a reading, by readings: the one that
# leaves half the budget at the error rate that many support at 95%, rounded down to 4 places (6,000
# allow 0.075%, so 99.84%). Fewer than 5 readings decide nothing for a critical-tier operation.
_AVAILABILITY_FROM = {5: 0.9981, 6: 0.9984}


def _leaves_nothing(readings: int) -> str:
    """What the cap says once there's a normal, as before: 200 ms leaves nothing while the slow first
    hour is one of ``readings`` hours of 1,000 requests."""
    return (
        f"{100 / readings:.1f}% of requests over the last {readings} hours take about 600 ms, so 200 ms leaves "
        "0% of the budget. It'll be looked at again as those requests leave the last 14 days."
    )


async def _first_hours(store, hours: int, first_ms: float = 600.0) -> None:
    """``hours`` hourly readings: 1,000 requests an hour at 100 ms, the first hour at ``first_ms``. With 0,
    only the hour going on, at ``first_ms``: a span up to 30 s ago, kept inside this hour."""
    if hours == 0:
        now = datetime.now(timezone.utc)
        end = now - min(timedelta(seconds=30), (now - now.replace(minute=0, second=0, microsecond=0)) / 2)
        await store.write_spans(get_tenant_id(), [_span(OPERATION, end, 1000.0, kind="SERVER", ms=first_ms)])
        return
    await _hourly(store, [("SERVER", 1000.0, False, first_ms)], hours=1, first=hours)
    if hours > 1:
        await _hourly(store, [("SERVER", 1000.0, False, 100.0)], hours=hours - 1)


def _an_hour_later(agent) -> MemoryTelemetryStore:
    """A store holding what the operation will have served by the next look, read fresh."""
    store = MemoryTelemetryStore()
    telemetry_store.set_backend(store)
    reads._baseline_cache.clear()
    agent._last_fingerprint_by_tenant.clear()
    return store


def _asked_for(model) -> list[list[str]]:
    """The types an LLM was asked to propose, call by call."""
    return [
        [t for entry in call.kwargs["data"]["operations"] for t in entry["missing_types"]]
        for call in model.analyze.call_args_list if call.kwargs["question"] == SLO_BUDGET_ANALYSIS_PROMPT
    ]


def _skips(analysis) -> list[dict[str, object]]:
    """What the agent says it skipped or waits for, less its availability waits: a critical-tier operation's
    clean requests decide no availability target under 4,512 of them, which these first hours don't reach
    (test_slo_availability_wait.py)."""
    return [s for s in analysis["skipped_proposals"] if "requests_so_far" not in s]


async def _skip_lines() -> list[str]:
    rows = (await storage.query_audit_entries(AuditQuery(action_types=("skip_slo_proposal",)), limit=20)).entries
    return [row.description for row in reversed(rows) if "requests_so_far" not in row.input_data]  # oldest first


def _waiting(readings: int) -> dict[str, object]:
    return {
        "service": SERVICE, "operation": OPERATION, "target": None, "slo_type": "latency",
        "hourly_readings": readings, "reason": WAIT,
    }


def _scripted(llm: bool, monkeypatch):
    """An LLM answering 648 ms for latency and 99% for availability, when ``llm``; the heuristics otherwise."""
    model = _says(_AVAILABILITY, _LLM_648)
    if llm:
        monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: model)
    return model


@pytest.mark.parametrize("readings", [0, 1, 2, 3, 4])
@pytest.mark.parametrize("llm", [False, True], ids=["heuristics", "LLM"])
async def test_a_new_operations_first_hours_get_no_latency_card_and_say_why(
    llm, readings, heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    """The slow first hour is all or half of 1 or 2 readings: the heuristics, and an LLM answering 648 ms,
    put a provisional card there, under a cap of about 1,200 or 700 ms. Now there's none until 5 hourly
    readings, and the LLM isn't asked for one. Its availability card comes once its sample decides it."""
    model = _scripted(llm, monkeypatch)
    await seed_operation(history=False)
    await _first_hours(memory_telemetry_store, readings)

    analysis = await _analysis(heuristic_slo_agent, _CURRENT)

    decided = readings >= 5
    assert [(p["type"], p["provisional"]) for p in analysis["proposals"]] == ([("availability", True)] if decided else [])
    assert _skips(analysis) == [_waiting(readings)]
    if llm:
        assert _asked_for(model) == ([["availability"]] if decided else [])


@pytest.mark.parametrize("readings", [5, 6])
@pytest.mark.parametrize("llm", [False, True], ids=["heuristics", "LLM"])
async def test_with_5_hourly_readings_its_latency_is_looked_at_as_before(
    llm, readings, heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    """The slow first hour is one of 5 or 6 readings, so the median is 100 ms: the 648 ms target comes
    down to the 200 ms cap, which leaves nothing while a fifth or a sixth of the requests are slow, so
    it isn't offered, and says why."""
    model = _scripted(llm, monkeypatch)
    await seed_operation(history=False)
    await _first_hours(memory_telemetry_store, readings)

    analysis = await _analysis(heuristic_slo_agent, _CURRENT)

    assert [(p["type"], p["provisional"]) for p in analysis["proposals"]] == [("availability", True)]
    assert _skips(analysis) == [{
        "service": SERVICE, "operation": OPERATION, "target": 200.0, "slo_type": "latency",
        "reason": _leaves_nothing(readings),
    }]
    if llm:
        assert _asked_for(model) == [["availability", "latency"]]


@pytest.mark.parametrize("llm", [False, True], ids=["heuristics", "LLM"])
async def test_an_hour_at_a_time_the_wait_is_said_once_and_the_first_look_comes_with_5_readings(
    llm, heuristic_slo_agent, monkeypatch,
):
    """Looked at an hour at a time from its first hour: the wait is said once, not every hour, and isn't a
    look at the operation, so with 5 readings its latency gets a first look, the LLM's when there is
    one, and what that finds is said too."""
    model = _scripted(llm, monkeypatch)
    await seed_operation(history=False)
    await storage.record_metrics(SERVICE, OPERATION, _CURRENT)

    await _first_hours(_an_hour_later(heuristic_slo_agent), 1)
    await _cycles(heuristic_slo_agent, 1)
    assert await _pending_types() == set()  # its availability waits for 4,512 requests
    assert await _skip_lines() == [f"No latency SLO proposed for {OPERATION} on {SERVICE}: {WAIT}"]

    for hours in (2, 3, 4):
        await _first_hours(_an_hour_later(heuristic_slo_agent), hours)
        await _cycles(heuristic_slo_agent, 1)
        assert await _pending_types() == set()
        assert len(await _skip_lines()) == 1  # a week apart

    await _first_hours(_an_hour_later(heuristic_slo_agent), 5)
    await _cycles(heuristic_slo_agent, 1)
    assert await _pending_types() == {"availability"}
    assert await _skip_lines() == [
        f"No latency SLO proposed for {OPERATION} on {SERVICE}: {WAIT}",
        f"No latency SLO proposed for {OPERATION} on {SERVICE}: {_leaves_nothing(5)}",
    ]
    if llm:
        assert _asked_for(model) == [["availability", "latency"]]


@pytest.mark.parametrize("readings", [0, 1, 2, 3, 4, 5, 6])
async def test_a_healthy_new_operation_waits_the_same_hours(readings, heuristic_slo_agent, memory_telemetry_store):
    """No slow start: its first hours could have been one, so it waits too, and with 5 readings gets
    the 108 ms card it got from its first look. Its availability card was 99.99% from its first look, on
    1,000 requests; now it comes at what its requests support, once they decide it."""
    await seed_operation(history=False)
    await _first_hours(memory_telemetry_store, readings, first_ms=100.0)

    analysis = await _analysis(heuristic_slo_agent, _CURRENT)

    cards = [(p["type"], p["target"], p["provisional"]) for p in analysis["proposals"]]
    availability = [("availability", _AVAILABILITY_FROM[readings], True)] if readings in _AVAILABILITY_FROM else []
    if readings < 5:
        assert cards == availability
        assert _skips(analysis) == [_waiting(readings)]
    else:
        assert cards == [*availability, ("latency", 108.0, True)]
        assert _skips(analysis) == []


async def _sdk_baseline(agent, monkeypatch) -> dict:
    """The AgentTel SDK states a p99 of 100 ms, and the server has none."""
    return await _analysis(agent, {**_CURRENT, "baseline_latency_p99_ms": 100.0}, server_baselines=False)


async def _server_baseline(agent, monkeypatch) -> dict:
    """The server's own, the SLI's week at 100 ms. On real traffic it needs a day of hours with requests,
    and those are hourly readings too, so it's given here as the week's read would give it."""
    async def week(tenant_id, keys, now):
        return {OperationKey(SERVICE, OPERATION): {"latency_p99_ms": 100.0, "error_rate": 0.0}}

    monkeypatch.setattr(slo_agent_module, "baseline_normals", week)
    return await _analysis(agent, _CURRENT, server_baselines=False)


@pytest.mark.parametrize("readings", [1, 4])
@pytest.mark.parametrize("baseline", [_sdk_baseline, _server_baseline], ids=["SDK", "server"])
async def test_with_a_baseline_the_first_hours_are_looked_at_as_before(
    baseline, readings, heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    """A known baseline is a normal from the first hour, so a healthy operation's card comes then, held
    to twice it, and not provisional."""
    await seed_operation(history=False)
    await _first_hours(memory_telemetry_store, readings, first_ms=100.0)

    analysis = await baseline(heuristic_slo_agent, monkeypatch)

    [latency] = [p for p in analysis["proposals"] if p["type"] == "latency"]
    assert (latency["target"], latency["provisional"]) == (108.0, False)
    assert _skips(analysis) == []


@pytest.mark.parametrize("baseline", [_sdk_baseline, _server_baseline], ids=["SDK", "server"])
async def test_with_a_baseline_a_slow_first_hour_is_held_to_its_cap(baseline, heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    """With a baseline of 100 ms there's a normal from the first hour, and the slow hour is looked at as
    before: leaving half the budget would take 600 ms, past the 200 ms cap, which leaves nothing, so
    it's skipped and says so, rather than waiting. The SDK states no error rate here, so its
    availability rests on 1,000 requests, and waits; the server's week has one."""
    await seed_operation(history=False)
    await _first_hours(memory_telemetry_store, 1)

    analysis = await baseline(heuristic_slo_agent, monkeypatch)

    assert [p["type"] for p in analysis["proposals"]] == ([] if baseline is _sdk_baseline else ["availability"])
    assert [(s["slo_type"], s["target"]) for s in _skips(analysis)] == [("latency", 200.0)]
    assert "so 200 ms leaves 0% of the budget." in _skips(analysis)[0]["reason"]


WAITING, SKIPPED = "Waiting to propose a latency SLO", "Skipped proposing an SLO"
# The reads of GET /api/audit that show a row's label: Home's recent actions, a service's page (its
# range), and the audit log filtered to the agent and the type.
_ROW_READS = (
    {"limit": 8},
    {"service": SERVICE, "from": "now-24h", "to": "now", "limit": 20},
    {"agent": "slo-agent", "action": "skip_slo_proposal"},
)


async def _skip_rows(client, params: dict) -> list[tuple[str, str]]:
    """The skips' rows of one read, newest first: (label, description). Not the availability waits (``_skips``)."""
    body = (await client.get("/api/audit", params=params)).json()
    return [
        (e["action_label"], e["description"]) for e in body["data"]
        if e["action_type"] == "skip_slo_proposal" and "requests_so_far" not in e["input_data"]
    ]


async def _skip_groups(client) -> list[tuple[str, int, bool]]:
    """What the Reliability Report counts of the skips (GET /api/audit/summary): (label, count, latency_wait)."""
    groups = (await client.get("/api/audit/summary")).json()["data"]
    return sorted(
        (g["action_label"], g["count"], g["latency_wait"]) for g in groups
        if "skip_slo_proposal" in g["action_types"] and not g["availability_wait"]
    )


async def test_the_wait_says_why_where_a_skip_does(client, heuristic_slo_agent, memory_telemetry_store, caplog):
    """The agent's action and its audit row, which Home's activity, a service's page and the audit log
    show under "Waiting to propose a latency SLO", the Reliability Report counts apart from the skips,
    and the server's log."""
    await seed_operation(history=False)
    await storage.record_metrics(SERVICE, OPERATION, _CURRENT)
    await _first_hours(memory_telemetry_store, 2)
    line = f"No latency SLO proposed for {OPERATION} on {SERVICE}: {WAIT}"

    with caplog.at_level(logging.INFO, logger="agenttel_server.agents.slo.agent"):
        await _cycles(heuristic_slo_agent, 1)
    assert f"Not proposing a latency SLO for {OPERATION} on {SERVICE}: {WAIT}" in caplog.messages

    # The action's description is the row's.
    [row] = [
        row for row in (await storage.query_audit_entries(AuditQuery(action_types=("skip_slo_proposal",)), limit=5)).entries
        if "requests_so_far" not in row.input_data
    ]
    assert (row.description, row.input_data["reason"], row.input_data["hourly_readings"], row.service, row.operation) == (
        line, WAIT, 2, SERVICE, OPERATION,
    )
    for params in _ROW_READS:
        assert await _skip_rows(client, params) == [(WAITING, line)], params
    # The Reliability Report says it waits, by the group's latency_wait (pages/report/words.ts).
    assert await _skip_groups(client) == [(WAITING, 1, True)]


async def test_a_skip_that_isnt_a_wait_still_reads_skipped(client, heuristic_slo_agent):
    """Looked at with 1 reading it waits; with 5 the cap leaves nothing, so it's skipped: a real skip,
    which still reads "Skipped proposing an SLO" where the wait reads as one. The rows are history, so
    both stay; the Reliability Report counts the skip, and not the wait, which the skip ended."""
    await seed_operation(history=False)
    await storage.record_metrics(SERVICE, OPERATION, _CURRENT)
    for hours in (1, 5):
        await _first_hours(_an_hour_later(heuristic_slo_agent), hours)
        await _cycles(heuristic_slo_agent, 1)

    said = f"No latency SLO proposed for {OPERATION} on {SERVICE}: "
    for params in _ROW_READS:
        assert await _skip_rows(client, params) == [
            (SKIPPED, said + _leaves_nothing(5)),
            (WAITING, said + WAIT),
        ], params
    assert await _skip_groups(client) == [(SKIPPED, 1, False)]


async def test_a_wait_the_agents_latency_proposal_ends_isnt_counted(client, heuristic_slo_agent):
    """A healthy operation waits at 1 reading; with 5 its latency is proposed (propose_slo with
    input_data.slo_type latency), which ends the wait: the Report counts both proposals and no wait,
    and the wait's row still reads as one."""
    await seed_operation(history=False)
    await storage.record_metrics(SERVICE, OPERATION, _CURRENT)
    for hours in (1, 5):
        await _first_hours(_an_hour_later(heuristic_slo_agent), hours, first_ms=100.0)
        await _cycles(heuristic_slo_agent, 1)

    assert await _pending_types() == {"availability", "latency"}
    groups = (await client.get("/api/audit/summary")).json()["data"]
    assert [(g["action_label"], g["count"], g["latency_wait"]) for g in groups] == [("Proposed an SLO", 2, False)]
    assert await _skip_rows(client, _ROW_READS[0]) == [(WAITING, f"No latency SLO proposed for {OPERATION} on {SERVICE}: {WAIT}")]


async def test_under_record_only_the_wait_reads_as_one_and_a_would_have_proposal_ends_it(client, heuristic_slo_agent):
    """Under record-only the agent only records what it would do, but a wait isn't gated by policy: at 1 reading
    its row reads "Waiting to propose a latency SLO" where the rows are shown, never "Would have skipped
    proposing an SLO", and the Reliability Report counts it as a wait. At 5 it would have proposed the latency
    SLO: that ends the wait as a proposal does, so the Report has no wait line, and the wait's row still reads
    as one."""
    heuristic_slo_agent.config = AgentConfig(policy="record-only")
    await seed_operation(history=False)
    await storage.record_metrics(SERVICE, OPERATION, _CURRENT)
    line = f"No latency SLO proposed for {OPERATION} on {SERVICE}: {WAIT}"

    await _first_hours(_an_hour_later(heuristic_slo_agent), 1, first_ms=100.0)
    await _cycles(heuristic_slo_agent, 1)

    for params in _ROW_READS:
        assert await _skip_rows(client, params) == [(WAITING, line)], params
    assert await _outcomes_by_group(client) == [(WAITING, 0, 1, True)]

    await _first_hours(_an_hour_later(heuristic_slo_agent), 5, first_ms=100.0)
    await _cycles(heuristic_slo_agent, 1)

    assert await _pending_types() == set()  # only recorded: nothing was proposed
    assert await _outcomes_by_group(client) == [("Would have proposed an SLO", 0, 2, False)]
    for params in _ROW_READS:
        assert await _skip_rows(client, params) == [(WAITING, line)], params


async def _outcomes_by_group(client) -> list[tuple[str, int, int, bool]]:
    """GET /api/audit/summary's groups: (label, count, outcomes.skipped, latency_wait). Not the availability waits."""
    groups = (await client.get("/api/audit/summary")).json()["data"]
    return sorted(
        (g["action_label"], g["count"], g["outcomes"]["skipped"], g["latency_wait"]) for g in groups if not g["availability_wait"]
    )


# The approved design's mixed Report: 7 operations still wait, and checkout · POST /pay, which waited at its
# first hour, was skipped at 5 because the cap leaves nothing.
_STILL_WAITING = [
    ("accounts", "GET /me"), ("accounts", "POST /login"), ("checkout", "GET /orders/{id}"), ("checkout", "POST /checkout"),
    ("storefront", "GET /products"), ("storefront", "GET /products/{id}"), ("storefront", "POST /cart"),
]


async def test_the_report_counts_the_7_still_waiting_and_not_the_one_skipped(client, heuristic_slo_agent):
    """The wait group counts 7 and never names POST /pay, which the skip group names; Home's, a service's
    and the audit log's rows still read the wait as one."""
    for i, (service, operation) in enumerate(_STILL_WAITING):  # as the agent says each wait
        entry = _waiting_entry(service, operation, i % 3)
        with in_the_gate("slo-agent"):
            await execute_skipped_proposal("slo-agent", AgentAction(
                id=str(ULID()), agent_id="slo-agent", action_type="skip_slo_proposal",
                description=f"No latency SLO proposed for {operation} on {service}: {entry['reason']}",
                params=dict(entry), tenant_id=get_tenant_id(),
            ))
    await seed_operation(history=False)
    await storage.record_metrics(SERVICE, OPERATION, _CURRENT)
    for hours in (1, 5):
        await _first_hours(_an_hour_later(heuristic_slo_agent), hours)
        await _cycles(heuristic_slo_agent, 1)

    groups = (await client.get("/api/audit/summary")).json()["data"]
    [waiting] = [g for g in groups if g["latency_wait"]]
    assert (waiting["action_label"], waiting["count"], waiting["subjects_total"]) == (WAITING, 7, 7)
    assert [(s["service"], s["operation"]) for s in waiting["subjects"]] == _STILL_WAITING[:5]
    [skipped] = [g for g in groups if g["action_label"] == SKIPPED]
    assert (skipped["count"], skipped["subjects"]) == (1, [{"service": SERVICE, "operation": OPERATION}])
    said = f"No latency SLO proposed for {OPERATION} on {SERVICE}: "
    for params in _ROW_READS:
        rows = [row for row in await _skip_rows(client, params) if row[1].startswith(said)]
        assert rows == [(SKIPPED, said + _leaves_nothing(5)), (WAITING, said + WAIT)], params


def _quiet_for_14_days(status: str = "pending") -> SloProposal:
    """A 110 ms card made 20 days ago, before its operation went quiet for 14 days; snoozed, its snooze
    ended an hour ago."""
    return SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION, slo_type=SloType.LATENCY,
        proposed_target=110.0, reasoning="Latency SLO based on normal p99 of 100 ms.", observed_baseline=100.0,
        headroom_pct=10.0, data_hours=72.0, created_at=_ago(days=20), status=status,
        snoozed_until=_ago(hours=1) if status == "snoozed" else None,
    )


@pytest.mark.parametrize("readings", [2, 3, 4])
async def test_a_waiting_latency_card_with_no_normal_isnt_given_a_new_target(readings, heuristic_slo_agent, memory_telemetry_store):
    """It's back with a few hours, the first at 600 ms. Its re-check took the heuristics' 648 ms under a
    cap of about 700 ms from 2 of them, and 200 ms from 3 or 4, whose median was the 100 ms the slow
    start could have been. With no normal to cap it at there's no new target: it keeps 110 ms, and its
    share is filled in."""
    await seed_operation(history=False)
    await _first_hours(memory_telemetry_store, readings)
    await storage.record_metrics(SERVICE, OPERATION, _CURRENT)
    card = _quiet_for_14_days()
    await storage.save_slo_proposal(card)

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(card.id)
    assert (stored.status, stored.proposed_target, stored.previous_target) == ("pending", 110.0, None)
    assert stored.observed_share == pytest.approx(1 - 1 / readings, abs=0.001)  # all but the slow hour, under 110 ms


@pytest.mark.parametrize("readings", [2, 4])
async def test_a_snooze_that_ends_before_there_is_a_normal_waits_for_one(readings, heuristic_slo_agent, memory_telemetry_store):
    """Its re-check would give it a new target, and there's no normal to cap one at, so it stays snoozed,
    at 110 ms, as it would with no traffic. Before, it came back at 648 ms from 2 readings, and at 200 ms
    from 4."""
    await seed_operation(history=False)
    await _first_hours(memory_telemetry_store, readings)
    await storage.record_metrics(SERVICE, OPERATION, _CURRENT)
    card = _quiet_for_14_days("snoozed")
    await storage.save_slo_proposal(card)

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(card.id)
    assert (stored.status, stored.proposed_target, stored.previous_target) == ("snoozed", 110.0, None)


@pytest.mark.parametrize("status", ["pending", "snoozed"])
async def test_with_5_readings_a_waiting_card_is_rechecked_under_the_cap(status, heuristic_slo_agent, memory_telemetry_store):
    """Then there's a normal, 100 ms: the re-check gives the card its new target, no higher than the 200 ms
    cap, and a snoozed one comes back."""
    await seed_operation(history=False)
    await _first_hours(memory_telemetry_store, 5)
    await storage.record_metrics(SERVICE, OPERATION, _CURRENT)
    card = _quiet_for_14_days(status)
    await storage.save_slo_proposal(card)

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(card.id)
    assert (stored.status, stored.proposed_target, stored.previous_target) == ("pending", 200.0, 110.0)
    assert "so 200 ms leaves 0% of the budget." in stored.reasoning


@pytest.mark.parametrize(("slow", "offered"), [(0.10, False), (0.03, True)])
async def test_a_partly_slow_first_hour_looked_at_after_6_hours_is_as_before(
    slow, offered, heuristic_slo_agent, memory_telemetry_store,
):
    """6 hours are past the wait. A tenth of the first hour slow is 1.7% of the requests: 200 ms leaves
    nothing, so it's skipped, until about 10 hours. 3% of it is 0.5%, and the card is offered."""
    await seed_operation(history=False)
    await _hourly(memory_telemetry_store, [("SERVER", 1000.0 * slow, False, 600.0), ("SERVER", 1000.0 * (1 - slow), False, 100.0)], hours=1, first=6)
    await _hourly(memory_telemetry_store, [("SERVER", 1000.0, False, 100.0)], hours=5)

    analysis = await _analysis(heuristic_slo_agent, _CURRENT)

    latency = [p for p in analysis["proposals"] if p["type"] == "latency"]
    assert bool(latency) is offered
    assert [s["slo_type"] for s in _skips(analysis)] == ([] if offered else ["latency"])
    assert all(p["target"] <= 200.0 for p in latency)


async def test_a_648_ms_card_from_before_is_held_to_the_cap_by_its_daily_recheck(heuristic_slo_agent, memory_telemetry_store):
    """A card made at 648 ms in the first hour, before the wait, re-checked a day on: the cap reads 26
    hours now, 200 ms, and the card comes down to it, risky, saying it leaves nothing."""
    await seed_operation(history=False)
    await _first_hours(memory_telemetry_store, 26)
    await storage.record_metrics(SERVICE, OPERATION, _CURRENT)
    card = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION, slo_type=SloType.LATENCY,
        proposed_target=648.0, reasoning="Latency SLO based on normal p99 of 602 ms.", observed_baseline=602.0,
        headroom_pct=7.6, data_hours=1.0, provisional=True, created_at=_ago(hours=25), rechecked_at=_ago(hours=25),
    )
    await storage.save_slo_proposal(card)

    await heuristic_slo_agent.run_cycle()

    stored = await storage.get_slo_proposal(card.id)
    assert (stored.status, stored.proposed_target, stored.previous_target, stored.risk.value) == ("pending", 200.0, 648.0, "risky")
    assert "so 200 ms leaves 0% of the budget." in stored.reasoning


async def _readings(store, plan: list[list[tuple[float, float]]], *, days_before: int = 0) -> None:
    """One hourly reading per item, oldest first, the last the hour just ended: each a list of (requests,
    ms) written at minute 30 of its hour. With ``days_before``, one request at 100 ms that many days
    before the first, as from a smoke test: a reading of its own."""
    top = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    first = top - len(plan) * HOUR + timedelta(minutes=30)
    await store.write_spans(get_tenant_id(), [
        *[_span(OPERATION, first + i * HOUR, requests, kind="SERVER", ms=ms) for i, hour in enumerate(plan) for requests, ms in hour],
        *([_span(OPERATION, first - timedelta(days=days_before), 1.0, kind="SERVER", ms=100.0)] if days_before else []),
    ])


_FAST = [(1000.0, 100.0)]
_TRICKLE = [(5.0, 100.0)]
# Starts that aren't a slow first clock hour: the hours a slow start touches, then the hour after it,
# again and again.
_STARTS = {
    # Started at :30, its first 60 minutes at 600 ms: all of its first hour, half of the next.
    "slow 60 minutes from :30": ([[(500.0, 600.0)], [(500.0, 600.0), (500.0, 100.0)]], _FAST),
    # Started at :55, its first 10 minutes at 600 ms: 83 in its first hour, 83 beside 917 in the next.
    "slow 10 minutes from :55": ([[(83.0, 600.0)], [(83.0, 600.0), (917.0, 100.0)]], _FAST),
    # A slow first hour, an hour at 100 ms, then a redeploy's slow hour.
    "slow again after a restart": ([[(1000.0, 600.0)], _FAST, [(1000.0, 600.0)]], _FAST),
    # A cold trickle: 5 requests at 600 ms in each of its first two hours, then 1,000 an hour.
    "a slow trickle for 2 hours": ([[(5.0, 600.0)], [(5.0, 600.0)]], _FAST),
    # The same, and it stays a trickle: 5 requests an hour at 100 ms. Each hour is a reading.
    "a slow trickle, then a trickle": ([[(5.0, 600.0)], [(5.0, 600.0)]], _TRICKLE),
}


def _plan(start: str, readings: int) -> list[list[tuple[float, float]]]:
    first, then = _STARTS[start]
    return (first + [then] * readings)[:readings]


@pytest.mark.parametrize("readings", [2, 3, 4, 5, 6])
@pytest.mark.parametrize("start", list(_STARTS))
@pytest.mark.parametrize("llm", [False, True], ids=["heuristics", "LLM"])
async def test_a_slow_start_that_isnt_a_clock_hour_is_held_to_the_cap_from_5_readings(
    llm, start, readings, heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    """Each of these makes 2 slow readings, so of 3 or 4 the median could be slow, and a 648 ms card went
    through under a cap of 1,200 or 700 ms (603 ms from the heuristics on a trickle). Under 5 readings,
    no card, and the wait is said. Of 5 the median is 100 ms, so nothing over 200 ms is offered."""
    _scripted(llm, monkeypatch)
    await seed_operation(history=False)
    await _readings(memory_telemetry_store, _plan(start, readings))

    analysis = await _analysis(heuristic_slo_agent, _CURRENT)

    latency = [p["target"] for p in analysis["proposals"] if p["type"] == "latency"]
    if readings < 5:
        assert latency == []
        assert _skips(analysis) == [_waiting(readings)]
    else:
        skipped = [(s["slo_type"], s["target"]) for s in _skips(analysis)]
        assert all(target <= 200.0 for target in latency)
        assert len(latency) + len(skipped) == 1 and all(target == 200.0 for _, target in skipped)


@pytest.mark.parametrize("readings", [3, 4, 5, 6])
@pytest.mark.parametrize("llm", [False, True], ids=["heuristics", "LLM"])
async def test_an_hour_days_before_is_a_reading_like_any_other(
    llm, readings, heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    """One request 3 days before a slow 60 minutes from :30, as from a smoke test. Every hour counts, so
    it's one of the readings and the slow start 2 of them. Of 3 or 4 that's no normal yet: the wait. Of 5,
    the median is 100 ms and nothing over 200 ms is offered. With the first hour of the 14 days left out,
    the smoke test's went, and the slow start was 2 of 3 or 4 hours: a 648 ms card, not provisional."""
    _scripted(llm, monkeypatch)
    await seed_operation(history=False)
    await _readings(memory_telemetry_store, _plan("slow 60 minutes from :30", readings - 1), days_before=3)

    analysis = await _analysis(heuristic_slo_agent, _CURRENT)

    latency = [p["target"] for p in analysis["proposals"] if p["type"] == "latency"]
    if readings < 5:
        assert latency == []
        assert _skips(analysis) == [_waiting(readings)]
    else:
        assert latency == []
        assert [(s["slo_type"], s["target"]) for s in _skips(analysis)] == [("latency", 200.0)]
        assert "so 200 ms leaves 0% of the budget." in _skips(analysis)[0]["reason"]


@pytest.mark.parametrize(("runs_days_ago", "readings"), [((13, 6), 4), ((20, 13, 6), 4), ((13, 6, 1), 6)])
async def test_a_job_that_runs_under_5_hours_in_14_days_gets_no_latency_proposal(
    runs_days_ago, readings, heuristic_slo_agent, memory_telemetry_store,
):
    """A weekly 10-minute job from :55, at 100 ms: each run is 2 readings, so 2 runs in the last 14 days
    are 4, and a run 20 days ago isn't one of them. With no baseline it waits for as long as it runs
    weekly. Before, it got a 108 ms card. A third run in the 14 days makes 6, and it gets that card."""
    await seed_operation(history=False)
    top = datetime.now(timezone.utc).replace(minute=0, second=0, microsecond=0)
    await memory_telemetry_store.write_spans(get_tenant_id(), [
        _span(OPERATION, top - timedelta(days=days) + offset, 500.0, kind="SERVER", ms=100.0)
        for days in runs_days_ago
        for offset in (-timedelta(minutes=2, seconds=30), timedelta(minutes=2, seconds=30))  # its 5 minutes each side of the hour
    ])

    analysis = await _analysis(heuristic_slo_agent, _CURRENT)

    latency = [p["target"] for p in analysis["proposals"] if p["type"] == "latency"]
    if readings < 5:
        assert latency == []
        assert _skips(analysis) == [_waiting(readings)]
    else:
        assert latency == [108.0]
        assert _skips(analysis) == []


async def test_with_the_store_down_nothing_is_said_to_wait(heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    """With no readings this run there's nothing to tell a new operation from one with weeks of them: no
    latency proposal (it waits for the readings, as before), and no wait said of it, which would then be
    held back a week. Its availability rests on the window's 6,000 spans at 0.1%, which can't say
    whether this critical-tier operation is at 99.9%: it waits too."""
    await seed_operation(history=False)
    await _first_hours(memory_telemetry_store, 2)
    await storage.record_metrics(SERVICE, OPERATION, _CURRENT)

    async def down(*_a, **_k):
        raise TelemetryStoreUnavailableError("down")

    monkeypatch.setattr(slo_agent_module, "baseline_histories", down)
    observations = await heuristic_slo_agent.observe()
    analysis = await heuristic_slo_agent.reason(observations)

    assert "short_of_a_normal_p99" not in observations
    assert analysis["proposals"] == []
    assert _skips(analysis) == []
    await _cycles(heuristic_slo_agent, 1)
    assert await _skip_lines() == []


async def test_the_cycle_that_brings_the_fifth_reading_reasons_again(heuristic_slo_agent, monkeypatch):
    """The readings aren't in what the agent fingerprints, and its metrics row and the hour its data
    starts in can stay the same from one hour to the next: the cycle with 5 readings still looks at its
    latency, rather than reuse the last cycle's wait."""
    await seed_operation(history=False)
    await storage.record_metrics(SERVICE, OPERATION, _CURRENT)
    for plan in ([_FAST] * 4 + [[]], [_FAST] * 5):  # the same first hour
        store = MemoryTelemetryStore()
        telemetry_store.set_backend(store)
        reads._baseline_cache.clear()
        await _readings(store, plan)
        await heuristic_slo_agent.run_cycle()  # the fingerprint kept

    assert await _pending_types() == {"availability", "latency"}
