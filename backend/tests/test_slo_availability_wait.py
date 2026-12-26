"""An availability proposal that waits for its sample says so, as a latency one waiting for hours does.

With no baseline error rate an availability target rests on the requests so far (sample.sample_decides). A
standard-tier operation failing 2% is under 99.5%, the tier's lowest typical target, so its card waits until
the target from the sample's 95% bound is within a 0.5-point step of the target from its measured rate: about
9,300 requests at 2%, 15,000 at 2.1%. Until then the agent records why, a week apart:

    skip_slo_proposal, input_data.requests_so_far ──▶ "Waiting to propose an availability SLO"
        (audit_facts.is_availability_wait), with ``detail``, the words the Activity shows
    the summary's group ──▶ availability_wait, only while the operation still waits at the range's end:
        an availability proposal, a real skip of one, a request, or an availability SLO made ends it
    an operation that stops waiting with none of those ──▶ after WAIT_ENDS_AFTER, a skip saying why ends it

How many requests it needs is worked out off the event loop, a few operations a cycle, and cached.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.slo import agent as slo_agent_module
from agenttel_server.agents.slo import sample
from agenttel_server.agents.slo.sample import availability_wait, never_decides, requests_needed
from agenttel_server.data.storage import storage
from agenttel_server.models.audit import AuditActivityCount, AuditQuery, ProposalWaitEnd
from agenttel_server.models.service import Service
from agenttel_server.models.slo import SloType
from agenttel_server.platform.audit_facts import (
    ends_availability_wait,
    ends_latency_wait,
    is_availability_wait,
)
from agenttel_server.platform.audit_labels import AVAILABILITY_WAIT_LABEL
from agenttel_server.platform.audit_summary import summarize_activity
from tests.sli_traffic import OPERATION, SERVICE, save_slo, seed_operation
from tests.test_slo_entry_rule_readers import _hourly
from tests.test_slo_proposal_per_type import _cycles

# The sketch pipeline's current numbers: enough spans in its window to look at the operation, failing 2%.
_CURRENT = {"computed_latency_p99_ms": 100.0, "computed_span_count": 6000.0, "computed_error_rate": 0.02}


def _sample(requests: float, failed: float, tier: str = "standard") -> dict[str, object]:
    """An operation's entry as reason() reads it, with no baseline: its SLI so far."""
    return {"tier": tier, "sli_requests": requests, "sli_errors": failed, "sli_error_rate": failed / requests}


@pytest.mark.parametrize(("rate", "about"), [
    (0.0, 900), (0.01, 4_800), (0.02, 9_300), (0.021, 15_000), (0.042, 57_000),
])
def test_requests_needed_at_a_rate(rate: float, about: int):
    """The four routes of the new-user test failed about 2%: at 2.1% a standard-tier operation's sample decides at
    about 15,000 requests, at 2% about 9,300. The count isn't monotonic in the rate, as the test compares two
    targets rounded onto 0.5-point steps."""
    needed = requests_needed(rate, "standard")
    assert needed is not None and abs(needed - about) <= about * 0.06


@pytest.mark.parametrize("rate", [0.01, 0.0175, 0.02, 0.0224, 0.025, 0.0274, 0.0299, 0.03])
def test_one_to_three_percent_failing_needs_5_000_to_55_000(rate: float):
    """What README.md says, and the site's plain OpenTelemetry page: roughly 5,000 to 55,000, and not smoothly,
    as 2.24% needs about 39,000 and 2.5% about 11,000 (2.99%, about 54,000, is the most in the band)."""
    needed = requests_needed(rate, "standard")
    assert needed is not None and 4_500 <= needed <= 55_000


def test_at_about_the_tiers_line_no_count_decides():
    """0.5% failing is right at 99.5%: no sample says which side the operation is on, so it waits for its baseline.
    Close to 10%, no count supports even 90%, the lowest target the agent proposes: that's another reason."""
    assert requests_needed(0.005, "standard") is None
    assert never_decides(0.005, "standard") == "floor"
    assert requests_needed(0.0995, "standard") is None
    assert never_decides(0.0995, "standard") == "lowest"


def test_working_out_how_many_requests_is_bounded_and_cached():
    """The whole search, at a rate no count decides, in well under the 30 s cycle; asked again, at once, from
    a later count too."""
    sample._first_deciding.cache_clear()
    started = time.perf_counter()
    assert requests_needed(0.00505, "standard") is None
    first = time.perf_counter() - started
    started = time.perf_counter()
    assert requests_needed(0.00505, "standard") is None
    assert sample.requests_needed_after(0.00505, "standard", 2_400.0) is None
    sample.requests_needed_after(0.00505, "standard", 2_400.0)
    again = time.perf_counter() - started
    assert first < 2.0, first
    assert again < first / 10, (first, again)


@pytest.mark.parametrize(("requests", "failed", "detail"), [
    (1_480, 31, (
        "2.1% of its requests fail so far (31 of 1,480). That's under 99.5%, so the agent sets a target it can keep "
        "only once it has about 14,000 requests at that rate, or 24 hours with requests if that comes first."
    )),
    (2_400, 12, (
        "0.5% of its requests fail so far (12 of 2,400), too close to 99.5% to tell which side it's on. "
        "The agent proposes once it has 24 hours with requests to take a normal error rate from."
    )),
    (400, 0, (
        "None of its 400 requests has failed so far. "
        "The agent proposes once about 900 have come in, or once it has 24 hours with requests."
    )),
    (1_000, 1, (
        "0.1% of its requests fail so far (1 of 1,000). "
        "The agent proposes once about 1,400 have come in, or once it has 24 hours with requests."
    )),
    (3_000, 298, (
        "9.9% of its requests fail so far (298 of 3,000), too many for its requests to support even 90%, the lowest "
        "availability target the agent proposes. The agent looks again once it has 24 hours with requests to take "
        "a normal error rate from."
    )),
    # Sampled spans weigh their requests: a fraction of a failure reads as one, as its rate does
    (1_000, 0.4, (
        "0.04% of its requests fail so far (0.4 of 1,000). "
        "The agent proposes once about 1,100 have come in, or once it has 24 hours with requests."
    )),
], ids=["under the line", "at the line", "none failed", "above the line", "close to 10%", "a fraction failed"])
def test_what_a_wait_says(requests: float, failed: float, detail: str):
    wait = availability_wait(_sample(requests, failed))
    assert wait is not None
    assert (wait["requests_so_far"], wait["failed_so_far"], wait["detail"]) == (requests, failed, detail)


def test_a_wait_never_names_fewer_requests_than_it_has():
    """At a rate whose smooth counts decide sooner, a sample that doesn't yet is told a count past its own."""
    for requests in range(1_000, 20_000, 250):
        failed = round(requests * 0.021)
        wait = availability_wait(_sample(requests, failed))
        if wait is not None and wait["requests_needed"] is not None:
            assert wait["requests_needed"] > requests


def test_nothing_waits_once_the_sample_decides_or_with_a_baseline():
    assert availability_wait(_sample(20_000, 420)) is None  # 2.1% of 20,000 decides a target
    assert availability_wait({**_sample(1_480, 31), "baseline_error_rate": 0.021}) is None
    assert availability_wait({"tier": "standard"}) is None  # nothing counted


@pytest.mark.parametrize(("action_type", "input_data", "wait", "ends_availability", "ends_latency"), [
    ("skip_slo_proposal", {"slo_type": "availability", "requests_so_far": 1480.0}, True, False, False),
    ("skip_slo_proposal", {"slo_type": "latency", "hourly_readings": 2}, False, False, False),
    ("skip_slo_proposal", {"slo_type": "availability", "target": 0.99}, False, True, False),
    ("skip_slo_proposal", {"slo_type": None}, False, True, True),  # stopped serving: an SLO of either type
    ("skip_slo_proposal", {"slo_type": "latency", "target": 200.0}, False, False, True),
    ("propose_slo", {"slo_type": "availability"}, False, True, False),
    ("propose_slo", {}, False, True, False),  # a proposal naming no type is availability's
    ("propose_slo", {"slo_type": "latency"}, False, False, True),
])
def test_what_is_an_availability_wait_and_what_ends_one(action_type, input_data, wait, ends_availability, ends_latency):
    assert is_availability_wait(action_type, input_data) is wait
    assert ends_availability_wait(action_type, input_data) is ends_availability
    assert ends_latency_wait(action_type, input_data) is ends_latency


def _row(action_type: str, at: datetime, *, wait: bool = False, ends: bool = False) -> AuditActivityCount:
    return AuditActivityCount(
        actor_kind="agent", actor="slo-agent", action_type=action_type, outcome="executed", service=SERVICE,
        operation=OPERATION, availability_wait=wait, ends_availability_wait=ends, count=1, last_at=at,
    )


def _groups(activity, wait_ends=()):
    groups, _ = summarize_activity(activity, [], [], {"slo-agent": "SLO Agent"}, wait_ends=wait_ends)
    return [(g.action_label, g.availability_wait, g.subjects_total) for g in groups]


def test_the_summary_counts_an_availability_wait_until_something_ends_it():
    now = datetime.now(timezone.utc)
    waited = _row("skip_slo_proposal", now - timedelta(hours=2), wait=True)
    assert _groups([waited]) == [(AVAILABILITY_WAIT_LABEL, True, 1)]
    # Proposed after: the wait is over, and the proposal counts in its own group
    proposed = _row("propose_slo", now - timedelta(hours=1), ends=True)
    assert _groups([waited, proposed]) == [("Proposed an SLO", False, 1)]
    # An availability SLO made on it, or one it has, ends it; a latency one doesn't
    made = ProposalWaitEnd(service=SERVICE, operation=OPERATION, slo_type="availability", last_at=now - timedelta(hours=1))
    assert _groups([waited], [made]) == []
    held = ProposalWaitEnd(service=SERVICE, operation=OPERATION, slo_type="availability", has_slo=True)
    assert _groups([waited], [held]) == []
    latency = ProposalWaitEnd(service=SERVICE, operation=OPERATION, slo_type="latency", has_slo=True)
    assert _groups([waited], [latency]) == [(AVAILABILITY_WAIT_LABEL, True, 1)]


async def _standard_tier_failing_two_percent(store) -> None:
    """2 hours of 1,000 requests, 20 of them failing each hour, on a standard-tier operation with no baseline."""
    await seed_operation(history=False)
    now = datetime.now(timezone.utc)
    await storage.save_service(Service(name=SERVICE, tier="standard", first_seen=now - timedelta(days=30), last_seen=now))
    await storage.record_metrics(SERVICE, OPERATION, _CURRENT)
    await _hourly(store, [("SERVER", 980.0, False), ("SERVER", 20.0, True)], hours=2)


async def _availability_wait_rows() -> list:
    rows = (await storage.query_audit_entries(AuditQuery(action_types=("skip_slo_proposal",)), limit=20)).entries
    return [row for row in rows if "requests_so_far" in row.input_data]


async def test_the_agent_says_what_an_availability_proposal_waits_for(client, heuristic_slo_agent, memory_telemetry_store):
    """Recorded once, a week apart, with what the Activity shows: the label, and the detail."""
    await _standard_tier_failing_two_percent(memory_telemetry_store)
    await _cycles(heuristic_slo_agent, 2)

    [row] = await _availability_wait_rows()
    detail = (
        "2% of its requests fail so far (40 of 2,000). That's under 99.5%, so the agent sets a target it can keep "
        "only once it has about 9,300 requests at that rate, or 24 hours with requests if that comes first."
    )
    assert (row.service, row.operation, row.input_data["slo_type"], row.input_data["target"]) == (
        SERVICE, OPERATION, "availability", None,
    )
    assert (row.input_data["requests_so_far"], row.input_data["failed_so_far"], row.input_data["detail"]) == (2000.0, 40.0, detail)
    assert row.description == f"No availability SLO proposed for {OPERATION} on {SERVICE}: 2% of its requests fail so far" + detail[len("2% of its requests fail so far"):]
    assert not [p for p in await storage.list_slo_proposals("pending") if p.slo_type == SloType.AVAILABILITY]

    body = (await client.get("/api/audit", params={"agent": "slo-agent", "action": "skip_slo_proposal"})).json()["data"]
    assert [e["action_label"] for e in body if "requests_so_far" in e["input_data"]] == [AVAILABILITY_WAIT_LABEL]
    groups = (await client.get("/api/audit/summary")).json()["data"]
    assert [(g["action_label"], g["subjects_total"]) for g in groups if g["availability_wait"]] == [(AVAILABILITY_WAIT_LABEL, 1)]

    # An availability SLO on the operation ends the wait in the summary
    await save_slo(SloType.AVAILABILITY, 0.95)
    groups = (await client.get("/api/audit/summary")).json()["data"]
    assert not [g for g in groups if g["availability_wait"]]


async def test_an_operation_with_an_availability_slo_doesnt_wait(heuristic_slo_agent, memory_telemetry_store):
    await _standard_tier_failing_two_percent(memory_telemetry_store)
    await save_slo(SloType.AVAILABILITY, 0.95)
    await _cycles(heuristic_slo_agent, 1)
    assert await _availability_wait_rows() == []


async def test_the_agent_works_out_its_waits_off_the_event_loop(heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    """How many requests a wait needs takes up to half a second to find, and the API shares the loop: a thread
    works the waits out, AVAILABILITY_WAITS_PER_CYCLE at most, and the rest stay due for the next cycle."""
    on_the_loop: list[bool] = []
    work = slo_agent_module._availability_waits

    def spy(entries):
        on_the_loop.append(threading.current_thread() is threading.main_thread())
        return work(entries)

    monkeypatch.setattr(slo_agent_module, "_availability_waits", spy)
    monkeypatch.setattr(slo_agent_module, "AVAILABILITY_WAITS_PER_CYCLE", 0)
    await _standard_tier_failing_two_percent(memory_telemetry_store)
    await _cycles(heuristic_slo_agent, 1)
    assert (on_the_loop, await _availability_wait_rows()) == ([], [])  # none worked out this cycle: still due

    monkeypatch.setattr(slo_agent_module, "AVAILABILITY_WAITS_PER_CYCLE", 20)
    await _cycles(heuristic_slo_agent, 1)
    assert on_the_loop == [False]
    assert len(await _availability_wait_rows()) == 1


async def _waiting_groups(client) -> list[tuple[str, int]]:
    groups = (await client.get("/api/audit/summary")).json()["data"]
    return [(g["action_label"], g["subjects_total"]) for g in groups if g["availability_wait"]]


async def _ended_rows() -> list[str]:
    """The skips that ended a wait, newest first."""
    rows = (await storage.query_audit_entries(AuditQuery(action_types=("skip_slo_proposal",)), limit=20)).entries
    return [row.description for row in rows if row.input_data.get("wait_ended")]


async def test_a_wait_ends_where_it_is_counted_once_the_operation_stops_waiting_for_an_hour(
    client, heuristic_slo_agent, memory_telemetry_store, monkeypatch,
):
    """An operation that drops under the traffic a proposal needs leaves what the agent looks at, with no proposal,
    skip or SLO to end its wait: Home went on counting it for a week. Out for under an hour, it still waits,
    with no row either way; out for longer, a skip says why, and that ends the wait. Back, it's said again at once."""
    await _standard_tier_failing_two_percent(memory_telemetry_store)
    await _cycles(heuristic_slo_agent, 1)
    assert await _waiting_groups(client) == [(AVAILABILITY_WAIT_LABEL, 1)]

    await storage.record_metrics(SERVICE, OPERATION, {**_CURRENT, "throughput_rpm": 0.5})
    await _cycles(heuristic_slo_agent, 2)
    assert (await _ended_rows(), await _waiting_groups(client)) == ([], [(AVAILABILITY_WAIT_LABEL, 1)])

    monkeypatch.setattr(slo_agent_module, "WAIT_ENDS_AFTER", timedelta(0))
    await _cycles(heuristic_slo_agent, 2)
    # Its latency wait (2 hours with requests of the 5) ends with it
    assert sorted(await _ended_rows()) == [
        f"No {slo_type} SLO proposed for {OPERATION} on {SERVICE}: it serves too few requests now for the agent "
        "to propose from. The agent looks again once it serves more."
        for slo_type in ("availability", "latency")
    ]
    assert await _waiting_groups(client) == []

    await storage.record_metrics(SERVICE, OPERATION, {**_CURRENT, "throughput_rpm": 600.0})
    await _cycles(heuristic_slo_agent, 1)
    assert len(await _availability_wait_rows()) == 2
    assert await _waiting_groups(client) == [(AVAILABILITY_WAIT_LABEL, 1)]


async def test_a_wait_something_settles_closes_with_no_row(heuristic_slo_agent, memory_telemetry_store):
    """An availability SLO made on it ends the wait where the waits are counted (proposal_wait_ends): the agent
    forgets the wait, and says nothing more of it."""
    await _standard_tier_failing_two_percent(memory_telemetry_store)
    await _cycles(heuristic_slo_agent, 1)
    key = slo_agent_module._open_wait_key(SERVICE, OPERATION, "availability")
    assert heuristic_slo_agent.memory.get(key)["left_at"] is None

    await save_slo(SloType.AVAILABILITY, 0.95)
    await _cycles(heuristic_slo_agent, 1)
    assert heuristic_slo_agent.memory.get(key) is None
    assert await _ended_rows() == []


def _entry(**fields: object) -> dict[str, object]:
    return {"service": SERVICE, "operation": OPERATION, "tier": "standard", "throughput_rpm": 60.0, **fields}


@pytest.mark.parametrize(("slo_type", "entry", "reason"), [
    ("availability", None,
     "it serves too few requests now for the agent to propose from. The agent looks again once it serves more."),
    ("availability", _entry(baseline_error_rate=0.12),
     "its normal error rate is 12%: at 10% or more, the agent proposes no availability SLO."),
    ("availability", _entry(sli_error_rate=0.15, sli_requests=4000.0, sli_errors=600.0),
     "15% of its requests fail now: at 10% or more, the agent proposes no availability SLO."),
    # Its sample decides now, but the LLM's first look gave nothing for it: the heuristics look again hourly
    ("availability", _entry(baseline_error_rate=0.02),
     "it no longer waits, but no proposal came of it this time. The agent looks again within the hour."),
    ("latency", _entry(latency_p99_ms=0.0),
     "it has no p99 latency now to set a target from. The agent looks again once it has one."),
], ids=["left what's looked at", "normal error rate 10% or more", "failing 10% or more now", "nothing came of it",
        "latency, no p99"])
async def test_each_way_a_wait_ends_says_why(heuristic_slo_agent, slo_type, entry, reason):
    """Every way out of a wait that nothing of its type comes of, an hour on: what the skip that ends it says."""
    key = slo_agent_module._open_wait_key(SERVICE, OPERATION, slo_type)
    an_hour_ago = (datetime.now(timezone.utc) - timedelta(hours=1, minutes=1)).isoformat()
    await heuristic_slo_agent.memory.set(
        key, {"service": SERVICE, "operation": OPERATION, "slo_type": slo_type, "left_at": an_hour_ago},
    )
    [ended] = await heuristic_slo_agent._ended_waits(
        waiting_now=set(), settled=set(), entries={(SERVICE, OPERATION): entry} if entry else {},
        now=datetime.now(timezone.utc),
    )
    assert (ended["slo_type"], ended["target"], ended["reason"], ended["wait_ended"]) == (slo_type, None, reason, True)
    assert not is_availability_wait("skip_slo_proposal", ended)
    assert (ends_availability_wait if slo_type == "availability" else ends_latency_wait)("skip_slo_proposal", ended)


async def test_a_wait_that_comes_back_within_the_hour_goes_on(heuristic_slo_agent):
    """Out for a cycle, it's marked when it left; back within WAIT_ENDS_AFTER, the mark goes, with no row."""
    key = slo_agent_module._open_wait_key(SERVICE, OPERATION, "availability")
    now = datetime.now(timezone.utc)
    await heuristic_slo_agent.memory.set(
        key, {"service": SERVICE, "operation": OPERATION, "slo_type": "availability", "left_at": None},
    )
    subject = (SERVICE, OPERATION, "availability")
    assert await heuristic_slo_agent._ended_waits(waiting_now=set(), settled=set(), entries={}, now=now) == []
    assert heuristic_slo_agent.memory.get(key)["left_at"] == now.isoformat()
    later = now + timedelta(minutes=30)
    assert await heuristic_slo_agent._ended_waits(waiting_now={subject}, settled=set(), entries={}, now=later) == []
    assert heuristic_slo_agent.memory.get(key)["left_at"] is None
