"""Covered and proposed are by operation and type: only the type that's missing is proposed.

Before skips, both types came together, so "this operation is covered" lost nothing. A skip leaves
latency out while availability goes on, and it has to come back once the outage has left the 14 days.
What a person turned down or removed still holds, type by type.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock

from ulid import ULID

from agenttel_server.agents.slo import agent as slo_agent_module
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig
from agenttel_server.models.audit import AuditQuery
from agenttel_server.models.slo import SloDefinition, SloProposal, SloType
from agenttel_server.platform.slo import reads
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.memory import MemoryTelemetryStore
from tests.sli_traffic import OPERATION, SERVICE, write_traffic
from tests.test_slo_proposal_floor import _heavy_tail, _operation


def _ago(**kwargs) -> datetime:
    return datetime.now(timezone.utc) - timedelta(**kwargs)


async def _steady(store) -> None:
    for h in range(1, 72):
        await write_traffic(store, SERVICE, OPERATION, requests=1000, latency_ms=100.0, at=_ago(hours=h, minutes=1))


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


