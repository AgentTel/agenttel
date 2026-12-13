"""Covered and proposed are by operation and type: only the type that's missing is proposed.

Before skips, both types came together, so "this operation is covered" lost nothing. A skip leaves
latency out while availability goes on, and it has to come back once the outage has left the 14 days.
What a person turned down or removed still holds, type by type.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

import pytest
from ulid import ULID

from agenttel_server.agents.slo import agent as slo_agent_module
from agenttel_server.agents.slo.prompts import SLO_BUDGET_ANALYSIS_PROMPT
from agenttel_server.data.storage import storage
from agenttel_server.llm.base import LLMResponse
from agenttel_server.models.agent import AgentConfig
from agenttel_server.models.audit import AuditQuery
from agenttel_server.models.service import Operation
from agenttel_server.models.slo import SloDefinition, SloProposal, SloType
from agenttel_server.platform.slo import reads
from agenttel_server.platform.telemetry_store import TelemetryStoreUnavailableError, telemetry_store
from agenttel_server.platform.telemetry_store.memory import MemoryTelemetryStore
from tests.sli_traffic import OPERATION, SERVICE, seed_operation, write_traffic
from tests.test_slo_proposal_floor import _heavy_tail, _operation


def _says(*proposals: dict) -> AsyncMock:
    async def analyze(*, system_prompt, data, question):
        if question != SLO_BUDGET_ANALYSIS_PROMPT:
            raise RuntimeError("decide() then submits them all")
        return LLMResponse(content=json.dumps({"proposals": list(proposals)}), model="m", usage={"input_tokens": 1, "output_tokens": 1})

    llm = AsyncMock()
    llm.analyze = AsyncMock(side_effect=analyze)
    return llm


def _asked(llm: AsyncMock) -> int:
    """Calls proposing SLOs: decide() has a call of its own about what to submit."""
    return sum(1 for call in llm.analyze.call_args_list if call.kwargs["question"] == SLO_BUDGET_ANALYSIS_PROMPT)


async def _cycles(agent, count: int) -> None:
    for _ in range(count):
        agent._last_fingerprint_by_tenant.clear()  # telemetry moves between runs, as it does live
        await agent.run_cycle()


_AVAILABILITY = {
    "service": SERVICE, "operation": OPERATION, "type": "availability", "target": 0.99, "baseline": 0.999, "headroom_pct": 1.0,
    "reasoning": "From the LLM",
}


def _ago(**kwargs) -> datetime:
    return datetime.now(timezone.utc) - timedelta(**kwargs)


async def _steady(store, error_rate: float = 0.0) -> None:
    """Three days of 1,000 requests an hour. ``error_rate``: of them, failed. A proposal's normal error
    rate is its SLI's, so a test's baseline is in its traffic, not only in the metrics."""
    for h in range(1, 72):
        await write_traffic(
            store, SERVICE, OPERATION, requests=1000, errors=1000 * error_rate, latency_ms=100.0, at=_ago(hours=h, minutes=1),
        )


async def _pending_types() -> set[str]:
    return {p.slo_type.value for p in await storage.list_slo_proposals("pending") if p.operation_name == OPERATION}


async def _skip_rows() -> list:
    return (await storage.query_audit_entries(AuditQuery(action_types=("skip_slo_proposal",)), limit=20)).entries


async def _the_outage_rolled_off(agent) -> None:
    """The store now holds 14 days with no outage in them, and the hour since the last look is up."""
    clean = MemoryTelemetryStore()
    telemetry_store.set_backend(clean)
    await _steady(clean)
    reads._baseline_cache.clear()
    await agent.memory.set(agent.cadence_key(f"skip_looked_{SERVICE}_{OPERATION}"), _ago(hours=2).isoformat())
    agent._last_fingerprint_by_tenant.clear()


def _slo(slo_type: SloType, target: float) -> SloDefinition:
    return SloDefinition(id=str(ULID()), name=slo_type.value, service_name=SERVICE, operation_name=OPERATION, slo_type=slo_type, target=target)


def _proposal(slo_type: SloType, status: str) -> SloProposal:
    return SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION, slo_type=slo_type,
        proposed_target=0.999 if slo_type == SloType.AVAILABILITY else 250.0, reasoning="r", observed_baseline=0.998,
        headroom_pct=20.0, status=status,
    )


async def test_a_skipped_latency_proposal_comes_back_once_availability_is_accepted(client, heuristic_slo_agent, memory_telemetry_store):
    await _operation()
    await _heavy_tail(memory_telemetry_store, slow=0.02)
    await heuristic_slo_agent.run_cycle()
    assert await _pending_types() == {"availability"}
    assert len(await _skip_rows()) == 1

    [availability] = [p for p in await storage.list_slo_proposals("pending") if p.operation_name == OPERATION]
    resp = await client.post(f"/api/slos/proposals/{availability.id}/accept")
    assert resp.status_code == 200
    assert await _pending_types() == set()

    await _the_outage_rolled_off(heuristic_slo_agent)
    await heuristic_slo_agent.run_cycle()

    [latency] = await storage.list_slo_proposals("pending")
    assert (latency.slo_type, latency.operation_name) == (SloType.LATENCY, OPERATION)
    assert len([s for s in await storage.list_slos() if s.operation_name == OPERATION]) == 1


async def test_a_skipped_latency_proposal_comes_back_with_availability_still_pending(heuristic_slo_agent, memory_telemetry_store):
    await _operation()
    await _heavy_tail(memory_telemetry_store, slow=0.02)
    await heuristic_slo_agent.run_cycle()

    await _the_outage_rolled_off(heuristic_slo_agent)
    await heuristic_slo_agent.run_cycle()

    assert await _pending_types() == {"availability", "latency"}
    assert len([p for p in await storage.list_slo_proposals("pending") if p.slo_type == SloType.AVAILABILITY]) == 1


async def test_while_its_still_too_slow_it_stays_a_skip_and_the_llm_isnt_asked(heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    await _operation()
    await _heavy_tail(memory_telemetry_store, slow=0.02)
    await heuristic_slo_agent.run_cycle()
    assert len(await _skip_rows()) == 1

    llm = AsyncMock()
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)
    reads_of_the_window = []
    real = slo_agent_module.baseline_windows

    async def counting(*args, **kwargs):
        reads_of_the_window.append(args)
        return await real(*args, **kwargs)

    monkeypatch.setattr(slo_agent_module, "baseline_windows", counting)
    analyses = []
    for _ in range(3):
        analyses.append(await heuristic_slo_agent.reason(await heuristic_slo_agent.observe()))

    assert [a["proposals"] for a in analyses] == [[], [], []]
    # Its first look since the skip, then not for an hour. The LLM isn't asked what heuristics can say.
    assert sum(1 for a in analyses if a["skipped_proposals"]) == 1
    assert len(reads_of_the_window) == 1
    llm.analyze.assert_not_called()
    assert await _pending_types() == {"availability"}


async def test_a_rejected_latency_proposal_and_an_accepted_availability_slo_get_no_new_card(heuristic_slo_agent, memory_telemetry_store):
    await _operation()
    await _steady(memory_telemetry_store)
    await storage.save_slo(_slo(SloType.AVAILABILITY, 0.999))
    await storage.save_slo_proposal(_proposal(SloType.LATENCY, "rejected"))

    await heuristic_slo_agent.run_cycle()

    assert await _pending_types() == set()
    assert await _skip_rows() == []


async def test_a_snoozed_latency_proposal_holds_the_same(heuristic_slo_agent, memory_telemetry_store):
    await _operation()
    await _steady(memory_telemetry_store)
    await storage.save_slo(_slo(SloType.AVAILABILITY, 0.999))
    snoozed = _proposal(SloType.LATENCY, "snoozed")
    snoozed.snoozed_until = datetime.now(timezone.utc) + timedelta(days=7)
    await storage.save_slo_proposal(snoozed)

    await heuristic_slo_agent.run_cycle()

    assert await _pending_types() == set()


async def test_a_removed_latency_slo_and_an_accepted_availability_slo_get_no_new_card(client, heuristic_slo_agent, memory_telemetry_store):
    await _operation()
    await _steady(memory_telemetry_store)
    latency = _slo(SloType.LATENCY, 300.0)
    await storage.save_slo(latency)
    await storage.save_slo(_slo(SloType.AVAILABILITY, 0.999))
    resp = await client.delete(f"/api/slos/{latency.id}")
    assert resp.status_code == 200

    await heuristic_slo_agent.run_cycle()

    assert await _pending_types() == set()


async def test_the_missing_type_is_proposed_and_the_llm_is_told_which(heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    await _operation()
    await _steady(memory_telemetry_store)
    await storage.save_slo(_slo(SloType.AVAILABILITY, 0.999))
    llm = AsyncMock()
    llm.analyze = AsyncMock(side_effect=RuntimeError("not today"))
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)

    await heuristic_slo_agent.run_cycle()

    assert await _pending_types() == {"latency"}
    [operation] = [o for o in llm.analyze.call_args_list[0].kwargs["data"]["operations"] if o["operation"] == OPERATION]
    assert operation["missing_types"] == ["latency"]


async def test_under_record_only_the_missing_type_is_recorded_once(heuristic_slo_agent, memory_telemetry_store):
    await _operation()
    await _steady(memory_telemetry_store)
    await storage.save_slo(_slo(SloType.AVAILABILITY, 0.999))
    heuristic_slo_agent.config = AgentConfig(policy="record-only")

    for _ in range(3):
        heuristic_slo_agent._last_fingerprint_by_tenant.clear()
        await heuristic_slo_agent.run_cycle()

    rows = (await storage.query_audit_entries(AuditQuery(action_types=("propose_slo",)), limit=20)).entries
    assert len([r for r in rows if r.operation == OPERATION]) == 1
    assert await _pending_types() == set()




async def test_a_type_the_llm_answered_nothing_for_isnt_asked_about_every_cycle(heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    """Up to about 2,880 calls a day per tenant: 10 of 10 changing cycles asked."""
    llm = _says(_AVAILABILITY)
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)
    await _operation()
    await _heavy_tail(memory_telemetry_store, slow=0.02)

    await _cycles(heuristic_slo_agent, 10)

    assert _asked(llm) == 1
    assert await _pending_types() == {"availability"}
    assert len(await _skip_rows()) == 1  # the heuristics looked, an hour's look at a time, and said why not


async def test_an_llm_that_answers_nothing_is_asked_once_and_the_heuristics_take_it_hourly(heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    llm = _says()
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)
    await _operation()
    await _steady(memory_telemetry_store)

    await _cycles(heuristic_slo_agent, 3)

    assert _asked(llm) == 1
    assert await _pending_types() == {"availability", "latency"}


async def test_a_type_the_numbers_cant_support_isnt_asked_about(heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    llm = _says()
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)
    await seed_operation(history=False)
    await storage.record_metrics(SERVICE, OPERATION, {"error_rate": 0.001, "baseline_error_rate": 0.001, "latency_p99_ms": 0.0, "throughput_rpm": 600.0})
    await _steady(memory_telemetry_store)
    await storage.save_slo(_slo(SloType.AVAILABILITY, 0.999))  # no p99 to base latency on: nothing to ask

    await _cycles(heuristic_slo_agent, 3)

    assert _asked(llm) == 0


async def test_errors_at_10_percent_as_normal_arent_asked_about_for_availability(heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    llm = _says()
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)
    await seed_operation(history=False)
    await storage.record_metrics(SERVICE, OPERATION, {
        "error_rate": 0.2, "baseline_error_rate": 0.2, "latency_p99_ms": 100.0, "baseline_latency_p99_ms": 100.0, "throughput_rpm": 600.0,
    })
    await _steady(memory_telemetry_store, error_rate=0.2)
    await storage.save_slo(_slo(SloType.LATENCY, 300.0))

    await _cycles(heuristic_slo_agent, 3)

    assert _asked(llm) == 0


async def test_the_llm_is_told_only_about_what_it_hasnt_answered(heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    llm = _says(_AVAILABILITY)
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)
    await _operation()
    await _steady(memory_telemetry_store)

    await _cycles(heuristic_slo_agent, 1)

    asked = [c for c in llm.analyze.call_args_list if c.kwargs["question"] == SLO_BUDGET_ANALYSIS_PROMPT]
    [operation] = [o for o in asked[0].kwargs["data"]["operations"] if o["operation"] == OPERATION]
    assert operation["missing_types"] == ["availability", "latency"]
    assert heuristic_slo_agent.cadence_stamp(f"llm_unanswered_{SERVICE}_{OPERATION}_latency")
    assert not heuristic_slo_agent.cadence_stamp(f"llm_unanswered_{SERVICE}_{OPERATION}_availability")


@pytest.mark.parametrize("failure", ["baseline_windows", "baseline_histories"])
async def test_a_failed_read_at_the_hourly_look_doesnt_let_a_skipped_card_out(failure, heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    """It came out at 108 ms, then a re-check took it to 200 ms: "leaves 0%", risky, and it stayed."""
    await _operation()
    await _heavy_tail(memory_telemetry_store, slow=0.02)
    await heuristic_slo_agent.run_cycle()
    assert await _pending_types() == {"availability"}

    async def down(*_a, **_k):
        raise TelemetryStoreUnavailableError("down")

    monkeypatch.setattr(slo_agent_module, failure, down)
    await heuristic_slo_agent.memory.set(heuristic_slo_agent.cadence_key(f"skip_looked_{SERVICE}_{OPERATION}"), _ago(hours=2).isoformat())
    heuristic_slo_agent._last_fingerprint_by_tenant.clear()
    await heuristic_slo_agent.run_cycle()

    assert await _pending_types() == {"availability"}
    assert heuristic_slo_agent.cadence_stamp(f"skipped_proposal_{SERVICE}_{OPERATION}")
    # Its next look is the usual hour off, not the next cycle: the store is what's wrong.
    assert heuristic_slo_agent.memory.get(heuristic_slo_agent.cadence_key(f"skip_looked_{SERVICE}_{OPERATION}")) > _ago(minutes=5).isoformat()


@pytest.mark.parametrize("failure", ["baseline_windows", "baseline_histories"])
async def test_a_failed_read_at_a_first_look_holds_latency_and_availability_goes_on(failure, heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    await _operation()
    await _heavy_tail(memory_telemetry_store, slow=0.02)

    async def down(*_a, **_k):
        raise TelemetryStoreUnavailableError("down")

    real = getattr(slo_agent_module, failure)
    monkeypatch.setattr(slo_agent_module, failure, down)
    await heuristic_slo_agent.run_cycle()

    assert await _pending_types() == {"availability"}
    assert await _skip_rows() == []

    monkeypatch.setattr(slo_agent_module, failure, real)
    heuristic_slo_agent._last_fingerprint_by_tenant.clear()
    await heuristic_slo_agent.run_cycle()

    assert len(await _skip_rows()) == 1  # with what it reads back, it's the skip it should have been


async def test_a_cached_analysis_doesnt_propose_twice(heuristic_slo_agent, memory_telemetry_store):
    """On identical observations the analysis is reused, and each type doubled every cycle."""
    await _operation()
    await _steady(memory_telemetry_store)

    for _ in range(3):
        await heuristic_slo_agent.run_cycle()  # the fingerprint stays

    pending = [p for p in await storage.list_slo_proposals("pending") if p.operation_name == OPERATION]
    assert sorted(p.slo_type.value for p in pending) == ["availability", "latency"]


@pytest.mark.parametrize("how", ["dismiss", "reject", "snooze"])
async def test_a_cached_analysis_doesnt_bring_back_a_card_a_person_turned_down(how, client, heuristic_slo_agent, memory_telemetry_store):
    await _operation()
    await _steady(memory_telemetry_store)
    await heuristic_slo_agent.run_cycle()
    cards = [p for p in await storage.list_slo_proposals("pending") if p.operation_name == OPERATION]
    assert len(cards) == 2
    for card in cards:
        assert (await client.post(f"/api/slos/proposals/{card.id}/{how}", json={"days": 7} if how == "snooze" else {})).status_code == 200

    for _ in range(3):
        await heuristic_slo_agent.run_cycle()  # the fingerprint stays: the same analysis, with its proposals

    assert await _pending_types() == set()
    assert {p.id for p in await storage.list_slo_proposals() if p.operation_name == OPERATION} == {c.id for c in cards}


async def test_a_long_baseline_doesnt_reach_audit_rows_or_tools(heuristic_slo_agent, memory_telemetry_store):
    """1 error in 3,000: 0.9996666666666667 in the audit row, the tool's output and the card."""
    await seed_operation(history=False)
    await storage.record_metrics(SERVICE, OPERATION, {
        "error_rate": 1 / 3000, "baseline_error_rate": 1 / 3000, "latency_p99_ms": 100.0, "baseline_latency_p99_ms": 100.0, "throughput_rpm": 600.0,
    })
    await _steady(memory_telemetry_store, error_rate=1 / 3000)

    await heuristic_slo_agent.run_cycle()

    [row] = [
        r for r in (await storage.query_audit_entries(AuditQuery(action_types=("propose_slo",)), limit=20)).entries
        if r.input_data.get("slo_type") == "availability"
    ]
    assert row.input_data["baseline"] == 0.999667
    [card] = [p for p in await storage.list_slo_proposals("pending") if p.slo_type == SloType.AVAILABILITY]
    assert card.observed_baseline == 0.999667


async def test_a_recheck_keeps_the_baseline_short_and_the_chip_whole():
    from agenttel_server.agents.slo.recheck import recheck_update

    update = recheck_update(
        _proposal(SloType.AVAILABILITY, "pending"), {"target": 0.9995, "baseline": 1 - 1 / 3000, "headroom_pct": 1.0, "reasoning": "r"},
        [], 100.0, False, datetime.now(timezone.utc),
    )
    assert update["observed_baseline"] == 0.999667


async def test_the_tool_serves_a_short_baseline():
    from agenttel_server.agents.slo.tools import SLOProposalQueryInput, _tool_list_slo_proposals
    from agenttel_server.models.capabilities import ToolCallContext

    proposal = _proposal(SloType.AVAILABILITY, "pending")
    proposal.observed_baseline = 1 - 1 / 3000
    await storage.save_slo_proposal(proposal)

    output = await _tool_list_slo_proposals(SLOProposalQueryInput(), ToolCallContext(tenant_id="ignored", caller_agent_id="slo-agent"))

    assert output.proposals[0].observed_baseline == 0.999667


async def test_an_llms_availability_target_is_rounded_as_the_heuristics_are(heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    llm = _says({**_AVAILABILITY, "target": 0.99947, "baseline": 0.9999})
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)
    await _operation()
    await _steady(memory_telemetry_store)

    await _cycles(heuristic_slo_agent, 1)

    [card] = [p for p in await storage.list_slo_proposals("pending") if p.slo_type == SloType.AVAILABILITY]
    assert card.proposed_target == 0.9995


@pytest.mark.parametrize("said", [1.0, 0.9999, 0.995, 0.99995])
async def test_a_cards_figure_and_chip_come_from_what_was_measured_not_the_llm(said, heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    """Measured 99.995%, target 99.99%, half the budget. An LLM's 1.0 read 100% and roomy, and 0.995 read 0%."""
    llm = _says({**_AVAILABILITY, "target": 0.9999, "baseline": said, "reasoning": "As the LLM has it"})
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)
    await seed_operation(history=False)
    await storage.record_metrics(SERVICE, OPERATION, {
        "error_rate": 0.00005, "baseline_error_rate": 0.00005, "latency_p99_ms": 100.0, "baseline_latency_p99_ms": 100.0, "throughput_rpm": 600.0,
    })
    await _steady(memory_telemetry_store, error_rate=0.00005)  # the same 0.005% in the store's real counts

    analysis = await heuristic_slo_agent.reason(await heuristic_slo_agent.observe())

    [proposal] = [p for p in analysis["proposals"] if p["type"] == "availability"]
    assert proposal["baseline"] == pytest.approx(0.99995)
    assert proposal["reasoning"].startswith("As the LLM has it")
    await heuristic_slo_agent.run_cycle()
    cards = [p for p in await storage.list_slo_proposals("pending") if p.slo_type == SloType.AVAILABILITY]
    [card] = cards
    assert card.observed_budget_left == 0.5


async def test_a_type_looked_at_hourly_and_one_still_asked_about_dont_make_two_cards(heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    """Availability answered but not submitted, so still asked about. Latency answered nothing, so hourly."""
    llm = _says(_AVAILABILITY)
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)
    await _operation()
    await _steady(memory_telemetry_store)

    await heuristic_slo_agent.reason(await heuristic_slo_agent.observe())  # decided nothing: nothing's pending
    await _cycles(heuristic_slo_agent, 1)

    assert sorted(p.slo_type.value for p in await storage.list_slo_proposals("pending") if p.operation_name == OPERATION) == ["availability", "latency"]


async def test_an_llm_is_kept_to_what_it_was_asked(heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    """Twice each type made two cards; an operation nobody saw got a risky card of its own."""
    llm = _says(
        {**_AVAILABILITY, "target": 0.9995},  # over the critical tier's lowest typical 99.9%, so the model's own
        {**_AVAILABILITY, "target": 0.9992},  # the same subject again
        {**_AVAILABILITY, "operation": "GET /ghost"},  # nobody saw it
        {**_AVAILABILITY, "service": "elsewhere"},
    )
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)
    await _operation()
    await _steady(memory_telemetry_store)

    await _cycles(heuristic_slo_agent, 1)

    [card] = await storage.list_slo_proposals("pending")
    assert (card.service_name, card.operation_name, card.slo_type, card.proposed_target) == (SERVICE, OPERATION, SloType.AVAILABILITY, 0.9995)


async def test_an_llm_cant_get_past_a_skip_by_answering_about_something_else(heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    """Asked about a new operation only, it also said latency at 9000 ms on the one in a lasting skip."""
    await _operation()
    await _heavy_tail(memory_telemetry_store, slow=0.02)
    await heuristic_slo_agent.run_cycle()
    assert await _pending_types() == {"availability"}

    new = "GET /new"
    await storage.save_operation(Operation(name=new, service_name=SERVICE, last_seen=_ago(minutes=1)))
    await storage.record_metrics(SERVICE, new, {"error_rate": 0.001, "baseline_error_rate": 0.001, "latency_p99_ms": 100.0, "baseline_latency_p99_ms": 100.0, "throughput_rpm": 600.0})
    llm = _says({"service": SERVICE, "operation": OPERATION, "type": "latency", "target": 9000.0, "baseline": 100.0, "headroom_pct": 1.0, "reasoning": "r"})
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)

    await _cycles(heuristic_slo_agent, 1)

    assert await _pending_types() == {"availability"}


@pytest.mark.parametrize("spelling", ["Latency", "LATENCY", " latency "])
async def test_an_llms_type_is_read_whatever_its_case(spelling, heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    """'Latency' read as availability, failed in the handler, and wrote a failed audit row every cycle."""
    llm = _says({"service": SERVICE, "operation": OPERATION, "type": spelling, "target": 130.0, "baseline": 100.0, "headroom_pct": 30.0, "reasoning": "r"})
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)
    await _operation()
    await _steady(memory_telemetry_store)

    await _cycles(heuristic_slo_agent, 1)

    [card] = await storage.list_slo_proposals("pending")
    assert (card.slo_type, card.proposed_target) == (SloType.LATENCY, 130.0)


async def test_an_llms_latency_target_stops_at_the_cap(client, heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    llm = _says({"service": SERVICE, "operation": OPERATION, "type": "latency", "target": 9000.0, "baseline": 100.0, "headroom_pct": 8900.0, "reasoning": "Roomy"})
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)
    await _operation()
    await _steady(memory_telemetry_store)

    await _cycles(heuristic_slo_agent, 1)

    [card] = await storage.list_slo_proposals("pending")
    assert card.proposed_target == 200.0
    assert card.reasoning == "Latency SLO based on normal p99 of 100 ms. Lowered from 9000 ms to 200 ms, twice the normal p99."
    assert card.headroom_pct == pytest.approx(100, abs=1)  # of the target it has now, not the 8900% of the one it wrote

    assert (await client.patch(f"/api/slos/proposals/{card.id}", json={"proposed_target": 150.0})).status_code == 200
    assert "Lowered from" not in (await storage.get_slo_proposal(card.id)).reasoning


@pytest.mark.parametrize("said", [0.99995, 0.99999, 1.0, 1.00001])
async def test_an_llms_target_doesnt_round_up_to_100(said, heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    """It read "100% availability", and Accept answered 422."""
    llm = _says({**_AVAILABILITY, "target": said, "baseline": 0.9999})
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)
    await _operation()
    await _steady(memory_telemetry_store)

    await _cycles(heuristic_slo_agent, 1)

    [card] = [p for p in await storage.list_slo_proposals("pending") if p.slo_type == SloType.AVAILABILITY]
    assert card.proposed_target == 0.9999


async def test_a_type_coming_from_both_looks_makes_one_card(heuristic_slo_agent, memory_telemetry_store, monkeypatch):
    """The LLM answers latency only as a read fails, then the read is back and the LLM raises: both
    looks brought availability, and two cards of it were pending."""
    llm = _says({"service": SERVICE, "operation": OPERATION, "type": "latency", "target": 200.0, "baseline": 100.0, "headroom_pct": 100.0, "reasoning": "r"})
    monkeypatch.setattr(slo_agent_module, "get_provider_for_scope", lambda *_a, **_k: llm)
    await _operation()
    await _steady(memory_telemetry_store)
    real = slo_agent_module.baseline_windows

    async def down(*_a, **_k):
        raise TelemetryStoreUnavailableError("down")

    monkeypatch.setattr(slo_agent_module, "baseline_windows", down)
    await _cycles(heuristic_slo_agent, 1)
    monkeypatch.setattr(slo_agent_module, "baseline_windows", real)
    llm.analyze = AsyncMock(side_effect=RuntimeError("no"))
    await _cycles(heuristic_slo_agent, 1)

    cards = [p for p in await storage.list_slo_proposals("pending") if p.slo_type == SloType.AVAILABILITY]
    assert len(cards) == 1
