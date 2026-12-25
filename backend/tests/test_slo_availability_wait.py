"""An availability proposal that waits for its sample says so, as a latency one waiting for hours does.

With no baseline error rate an availability target rests on the requests so far (sample.sample_decides). A
standard-tier operation failing 2% is under 99.5%, the tier's lowest typical target, so its card waits until
the target from the sample's 95% bound is within a 0.5-point step of the target from its measured rate: about
9,300 requests at 2%, 15,000 at 2.1%. Until then the agent records why, a week apart:

    skip_slo_proposal, input_data.requests_so_far ──▶ "Waiting to propose an availability SLO"
        (audit_facts.is_availability_wait), with ``detail``, the words the Activity shows
    the summary's group ──▶ availability_wait, only while the operation still waits at the range's end:
        an availability proposal, a real skip of one, a request, or an availability SLO made ends it
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.slo.sample import availability_wait, requests_needed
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


def test_at_about_the_tiers_line_no_count_decides():
    """0.5% failing is right at 99.5%: no sample says which side the operation is on, so it waits for its baseline."""
    assert requests_needed(0.005, "standard") is None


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
], ids=["under the line", "at the line", "none failed", "above the line"])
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
