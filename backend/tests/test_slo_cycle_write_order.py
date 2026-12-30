"""A cycle writes its skips before its proposals, and the lists of what the agents did read newest
first, so a cycle's proposals read above its skips.

    decide() ──▶ skip_slo_proposal: stopped serving, a wait for a normal p99, the cap's skip
             ──▶ propose_slo
             ──▶ the re-check, burn alerts, target changes, budget impact, the report, as before
    act(), one action at a time in that order: each writes its audit row, its time read as it's made
    newest first, by (timestamp, id): what the cycle proposed, then what it didn't

Home's SLO agent card says the agent's newest row (GET /api/audit?agent=slo-agent&actor=agent&limit=1):
after a new operation's first cycle that's "Proposed an SLO · checkout", not the line saying why its
latency waits; after a cycle with a skip and no proposal, it's the skip. Home's recent actions, a
service's page, the agent's Activity and GET /api/feed read newest first too. The agent's recent
actions are oldest first, in the order the actions ran, so the proposal is the last of them. A row's
time is read after the one before it was written, so a process's rows can't share one while its clock
moves forward; if two did, their ids, ULIDs made in order within a millisecond, would put the later
first.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
import ulid
from ulid import ULID

from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentAction
from agenttel_server.models.audit import AuditQuery
from agenttel_server.models.service import Service
from agenttel_server.models.slo import SloType
from agenttel_server.platform import audit as audit_module
from agenttel_server.platform.audit import audit_logger
from agenttel_server.platform.audit_labels import routine_action_types
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.memory import MemoryTelemetryStore
from tests.sli_traffic import OPERATION, SERVICE, save_slo, seed_operation
from tests.test_slo_entry_rule_readers import _span
from tests.test_slo_latency_first_hours import _CURRENT, WAIT, _first_hours

PROPOSED, SKIPPED, WAITING = "Proposed an SLO", "Skipped proposing an SLO", "Waiting to propose a latency SLO"
_AVAILABILITY = f"Propose availability SLO for {OPERATION} on {SERVICE}"
_LATENCY_SKIP = f"No latency SLO proposed for {OPERATION} on {SERVICE}"
_WAIT_LINE = f"{_LATENCY_SKIP}: {WAIT}"  # the wait's whole line, as ruled
_OTHER = "GET /cart"


def _newest_first(skip: str) -> list[tuple[str, str]]:
    """Newest first, as each list reads after the cycle: (label, the description up to its colon). The
    latency row reads ``skip``: WAITING for a wait for a normal p99, SKIPPED for the cap's skip."""
    return [(PROPOSED, _AVAILABILITY), (skip, _LATENCY_SKIP)]


@pytest.fixture(params=["memory", "postgres"])
def store(request):
    """The telemetry store the agent reads, the in-memory one or Postgres's; the audit log is Postgres's."""
    if request.param == "memory":
        telemetry_store.set_backend(MemoryTelemetryStore())
    return telemetry_store  # the proxy: Postgres's, as the autouse fixture set it, unless replaced above


def _read(entries: list[dict]) -> list[tuple[str, str]]:
    return [(e["action_label"], e["description"].split(":")[0]) for e in entries]


async def _card(client) -> list[dict]:
    """Home's SLO agent card's read (SloAgentCard.tsx, useLatestAgentAction): the agent's newest row."""
    return (await client.get("/api/audit", params={"agent": "slo-agent", "actor": "agent", "limit": 1})).json()["data"]


async def _steady_hours(store, operation: str, hours: int) -> None:
    """``hours`` hourly readings of 1,000 requests at 100 ms for ``operation``, mid-hour, an hour apart."""
    now = datetime.now(timezone.utc)
    await store.write_spans(get_tenant_id(), [
        _span(operation, now - timedelta(hours=h, minutes=30), 1000.0, kind="SERVER", ms=100.0)
        for h in range(1, hours + 1)
    ])


async def _standard_tier() -> None:
    """The service at the standard tier: the 1,000 or 2,000 requests with none failed here decide its
    operations' availability (99.5% at 95%), where a critical-tier one waits for about 3,000
    (test_slo_proposal_sample_bound.py). The tier doesn't change the order rows are written in."""
    service = await storage.get_service(SERVICE)
    await storage.save_service(Service(name=SERVICE, tier="standard", first_seen=service.first_seen, last_seen=service.last_seen))


async def _after_one_cycle(agent, store, readings: int) -> list[str]:
    """A new operation, 1,000 requests an hour at 100 ms with its first hour at 600 ms, ``readings``
    hourly readings in: one cycle. The types of what it did, in the order it did them."""
    await seed_operation(history=False)
    await _standard_tier()
    await storage.record_metrics(SERVICE, OPERATION, _CURRENT)
    await _first_hours(store, readings)
    return [a.action_type for a in await agent.run_cycle()]


async def _assert_proposal_reads_first(client, agent, skip: str) -> None:
    """Each newest-first reader, after the cycle: the proposal above the skip (its label ``skip``)."""
    # Home's SLO agent card, and the read behind it.
    assert [(e["action_label"], e["service"]) for e in await _card(client)] == [(PROPOSED, SERVICE)]
    page = await storage.query_audit_entries(
        AuditQuery(agent_id="slo-agent", actor_kind="agent", exclude_action_types=tuple(sorted(routine_action_types()))),
        limit=1,
    )
    assert [e.action_type for e in page.entries] == ["propose_slo"]
    # Home's recent actions (useRecentActions), a service's "What the agents did here", the agent's
    # Activity and the audit log page: the same API, newest first.
    for params in (
        {"limit": 20},
        {"service": SERVICE, "from": "now-24h", "to": "now", "limit": 10},
        {"agent": "slo-agent", "from": "now-7d", "limit": 50},
        {},
    ):
        assert _read((await client.get("/api/audit", params=params)).json()["data"]) == _newest_first(skip), params
    # GET /api/feed, what was handled for you.
    feed = (await client.get("/api/feed")).json()["data"]["handledForYou"]
    assert [item["headline"].split(":")[0] for item in feed] == [d for _, d in _newest_first(skip)]
    # The agent's recent actions (GET /api/agents/slo-agent), oldest first: the proposal the last.
    recent = agent.info.recent_actions
    assert [a.action_type for a in recent] == ["skip_slo_proposal", "propose_slo"]


@pytest.mark.parametrize("readings", [0, 2])
async def test_a_new_operations_first_cycle_writes_its_wait_before_its_proposal(
    readings, client, heuristic_slo_agent, store,
):
    """Its first minutes (the common first look) or 2 hours in: its availability is proposed, and its
    latency waits for a normal p99, which is said. The wait is written first, so the card and every
    list read the proposal first."""
    done = await _after_one_cycle(heuristic_slo_agent, store, readings)

    await _assert_proposal_reads_first(client, heuristic_slo_agent, WAITING)
    assert done == ["skip_slo_proposal", "propose_slo"]
    # The wait's whole line where it's shown in full: a service's page, and the feed's headline.
    page = (await client.get("/api/audit", params={"service": SERVICE, "from": "now-24h", "to": "now", "limit": 10})).json()
    assert [e["description"] for e in page["data"] if e["action_type"] == "skip_slo_proposal"] == [_WAIT_LINE]
    feed = (await client.get("/api/feed")).json()["data"]["handledForYou"]
    assert [i["headline"] for i in feed if i["action_type"] == "skip_slo_proposal"] == [_WAIT_LINE]


async def test_a_cycle_with_a_skip_and_no_proposal_shows_the_skip(client, heuristic_slo_agent, store):
    """Its availability is already an SLO and its latency waits, 2 hours in: the cycle's one row that
    isn't routine is the wait, so the card shows it."""
    await seed_operation(history=False)
    await storage.record_metrics(SERVICE, OPERATION, _CURRENT)
    await _first_hours(store, 2)
    await save_slo(SloType.AVAILABILITY, 0.99)

    done = [a.action_type for a in await heuristic_slo_agent.run_cycle()]

    assert [t for t in done if t not in routine_action_types()] == ["skip_slo_proposal"]
    assert [(e["action_label"], e["service"], e["description"]) for e in await _card(client)] == [
        (WAITING, SERVICE, _WAIT_LINE),
    ]


async def test_two_new_operations_in_one_cycle_read_their_proposals_above_their_waits(
    client, heuristic_slo_agent, store,
):
    """Two new operations, 2 hours in, in one cycle: both waits are written, then both proposals. Newest
    first, every list reads the cycle's rows in the reverse of that, its two proposals on top, and the
    card shows a proposal."""
    for operation in (OPERATION, _OTHER):
        await seed_operation(SERVICE, operation, history=False)
        await storage.record_metrics(SERVICE, operation, _CURRENT)
    await _standard_tier()
    await _first_hours(store, 2)
    await _steady_hours(store, _OTHER, 2)

    done = [(a.action_type, a.params["operation"]) for a in await heuristic_slo_agent.run_cycle()]

    assert [t for t, _ in done] == ["skip_slo_proposal", "skip_slo_proposal", "propose_slo", "propose_slo"]
    assert {op for _, op in done[:2]} == {op for _, op in done[2:]} == {OPERATION, _OTHER}
    for params in ({"limit": 20}, {"service": SERVICE, "from": "now-24h", "to": "now", "limit": 10}):
        rows = (await client.get("/api/audit", params=params)).json()["data"]
        assert [(e["action_type"], e["operation"]) for e in rows] == done[::-1], params
    feed = (await client.get("/api/feed")).json()["data"]["handledForYou"]
    assert [i["action_type"] for i in feed] == [t for t, _ in done[::-1]]
    assert [(e["action_label"], e["operation"]) for e in await _card(client)] == [(PROPOSED, done[-1][1])]


async def test_the_caps_skip_is_written_before_the_proposal_beside_it(client, heuristic_slo_agent, store):
    """5 readings, the first slow: there's a normal, and the cap's 200 ms leaves nothing, so latency is
    skipped as before, and availability proposed in the same cycle. The skip is written first too."""
    done = await _after_one_cycle(heuristic_slo_agent, store, 5)

    rows = (await client.get("/api/audit", params={"agent": "slo-agent", "action": "skip_slo_proposal"})).json()["data"]
    assert "so 200 ms leaves 0% of the budget." in rows[0]["description"]  # the cap's, not the wait
    await _assert_proposal_reads_first(client, heuristic_slo_agent, SKIPPED)
    assert done == ["skip_slo_proposal", "propose_slo"]


async def test_decide_puts_every_skip_before_the_proposals(heuristic_slo_agent):
    """Whatever the skips are, in their own order, and the proposals in theirs: the skips first."""
    proposal = {"service": SERVICE, "target": 0.999, "baseline": 0.9995, "headroom_pct": 0.05, "confidence": 0.6}
    analysis = {
        "proposals": [
            {**proposal, "operation": "POST /pay", "type": "availability"},
            {**proposal, "operation": "GET /cart", "type": "availability"},
        ],
        "skipped_proposals": [
            {"service": SERVICE, "operation": "GET /old", "target": None, "slo_type": None, "reason": "stopped."},
            {"service": SERVICE, "operation": "POST /pay", "target": None, "slo_type": "latency", "hourly_readings": 2,
             "reason": "waits."},
            {"service": SERVICE, "operation": "GET /cart", "target": 200.0, "slo_type": "latency", "reason": "capped."},
        ],
    }

    actions = await heuristic_slo_agent.decide(analysis)

    assert [(a.action_type, a.params["operation"]) for a in actions] == [
        ("skip_slo_proposal", "GET /old"), ("skip_slo_proposal", "POST /pay"), ("skip_slo_proposal", "GET /cart"),
        ("propose_slo", "POST /pay"), ("propose_slo", "GET /cart"),
    ]


async def test_decide_keeps_what_follows_the_proposals_in_its_order(heuristic_slo_agent, monkeypatch):
    """A cycle that skips and proposes, re-checks a card, raises a burn alert, clears another, recommends a target,
    weighs an incident's impact and reports: the skips, the proposals, then the rest in the order they
    had before. The re-check and the recommendation need days of traffic to be due, so they're stood in
    for here; the rest are decided from what's given."""
    def one(action_type: str):
        async def decided(*_a, **_k) -> list[AgentAction]:
            return [AgentAction(id=str(ULID()), agent_id="slo-agent", action_type=action_type, description=action_type,
                                tenant_id=get_tenant_id())]
        return decided

    monkeypatch.setattr(heuristic_slo_agent, "_decide_rechecks", one("recheck_slo_proposals"))
    monkeypatch.setattr(heuristic_slo_agent, "_decide_target_adjustments", one("recommend_target_adjustment"))
    budget = {
        "slo_id": "slo-old", "slo_name": "old", "service": SERVICE, "operation": "GET /old", "slo_type": "availability",
        "budget_remaining": 0.5, "burn_rate": 20.0,
        "burn_alerts": [{"severity": "page", "threshold": 14.4, "long_window_hours": 1, "short_window_minutes": 5,
                         "long_burn_rate": 20.0, "short_burn_rate": 20.0}],
    }
    impact = {
        "incident_id": "inc-1", "incident_title": "Errors on GET /old", "incident_severity": "high", "slo_id": "slo-old",
        "slo_name": "old", "service": SERVICE, "operation": "GET /old", "burn_rate_during_incident": 20.0,
        "budget_remaining": 0.5, "estimated_budget_consumed_pct": 10.0,
    }
    analysis = {
        "proposals": [{"service": SERVICE, "operation": OPERATION, "type": "availability", "target": 0.999,
                       "baseline": 0.9995, "headroom_pct": 0.05, "confidence": 0.6}],
        "skipped_proposals": [{"service": SERVICE, "operation": OPERATION, "target": None, "slo_type": "latency",
                               "hourly_readings": 2, "reason": WAIT}],
        "budgets": [budget],
        "cleared_burn_alerts": [{
            "slo_id": "slo-quiet", "slo_name": "quiet", "service": SERVICE, "operation": "GET /quiet",
            "slo_type": "availability", "budget_remaining": 0.9, "reason": "stopped_firing",
            "severities": [{"severity": "critical", "fired_at": "2030-01-01T00:00:00+00:00"}],
        }],
        "incident_correlations": [impact],
    }

    actions = await heuristic_slo_agent.decide(analysis)

    assert [a.action_type for a in actions] == [
        "skip_slo_proposal", "propose_slo", "recheck_slo_proposals", "burn_rate_alert", "burn_rate_alert_cleared",
        "recommend_target_adjustment",
        "incident_budget_impact", "generate_slo_report",
    ]


async def test_rows_written_at_one_time_read_newest_first_in_the_order_written(client, monkeypatch):
    """The tie-break: rows with the same time read by their ids, so the last written reads first. 20
    rows at one time, alternately a skip and a proposal. The ULIDs' clock is stopped too, so all 20 ids
    fall in one millisecond and only the order they're made in within it (python-ulid's) can order them."""
    at = datetime(2026, 11, 7, 12, 0, 0, 123456, tzinfo=timezone.utc)

    class _Stopped(datetime):
        @classmethod
        def now(cls, tz=None):
            return at

    class _StoppedClock:
        """What python-ulid reads the time from, stopped at ``at``."""

        @staticmethod
        def time_ns() -> int:
            return int(at.timestamp()) * 1_000_000_000 + at.microsecond * 1_000

        @staticmethod
        def time() -> float:
            return at.timestamp()

    monkeypatch.setattr(audit_module, "datetime", _Stopped)
    monkeypatch.setattr(ulid, "time", _StoppedClock)
    written = []
    for i in range(20):
        action_type = ("skip_slo_proposal", "propose_slo")[i % 2]
        entry = await audit_logger.log_action(
            agent_id="slo-agent", action_type=action_type, description=f"row {i}",
            input_data={"service": SERVICE, "operation": OPERATION},
        )
        written.append(entry.id)

    rows = (await storage.query_audit_entries(AuditQuery(agent_id="slo-agent"), limit=50)).entries
    assert {e.timestamp for e in rows} == {at}
    assert {ULID.from_str(i).milliseconds for i in written} == {at.microsecond // 1000 + int(at.timestamp()) * 1000}
    assert [e.id for e in rows] == written[::-1]
    assert [(e["description"], e["action_label"]) for e in await _card(client)] == [("row 19", PROPOSED)]
