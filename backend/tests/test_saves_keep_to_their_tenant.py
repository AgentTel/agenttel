"""A save names its row by id, and the id is the whole primary key of a table every tenant shares.

    tenant A saves a row ──▶ tenant B saves with the same id ──▶ AnotherTenantsRowError,
                                                                 A's row as it was, nothing in B
    tenant A saves the row again ─────────────────────────────▶ it's updated, as before

Each save below is an upsert on that id (platform/storage/tenant_rows.py).
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any

import pytest

from agenttel_server.models.approval import ApprovalRequest, ApprovalStatus
from agenttel_server.models.audit import AuditEntry
from agenttel_server.models.incident import Incident, IncidentEvent, Severity
from agenttel_server.models.notification import NotificationChannel
from agenttel_server.models.slo import SloBudget, SloDefinition, SloProposal, SloType
from agenttel_server.platform.context import set_tenant_id
from agenttel_server.platform.storage import storage
from agenttel_server.platform.storage.tenant_rows import AnotherTenantsRowError

NOW = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)


@dataclass(frozen=True)
class Save:
    """One kind of save: ``save(row_id, version)`` writes version 1, 2 or 3 of the row;
    ``read(row_id)`` is what the current tenant holds of it, None for nothing."""

    table: str
    save: Callable[[str, int], Awaitable[Any]]
    read: Callable[[str], Awaitable[Any]]


async def _channel(row_id: str, version: int) -> None:
    await storage.save_channel(NotificationChannel(
        id=row_id, channel_type="webhook", enabled=version != 3, config={"url": f"https://hooks.example.com/{version}"},
    ))


async def _read_channel(row_id: str) -> Any:
    channel = await storage.get_channel(row_id)
    return None if channel is None else (channel.channel_type, channel.enabled, channel.config)


async def _approval(row_id: str, version: int) -> None:
    status = ApprovalStatus.PENDING if version == 1 else ApprovalStatus.APPROVED
    await storage.save_approval(ApprovalRequest(
        id=row_id, agent_id="error-budget-agent", action_id=f"action-{row_id}",
        action_type="enforce_deployment_freeze", description="freeze checkout", reasoning="burning",
        status=status, resolved_by=None if version == 1 else f"person-{version}",
    ))


async def _read_approval(row_id: str) -> Any:
    approval = await storage.get_approval(row_id)
    return None if approval is None else (approval.status, approval.resolved_by)


async def _alert_rule(row_id: str, version: int) -> None:
    await storage.save_alert_rule({
        "id": row_id, "service_name": f"svc-{row_id}", "operation_name": "GET /cart", "metric_name": "error_rate",
        "threshold": version / 100,
    })


async def _read_alert_rule(row_id: str) -> Any:
    rule = await storage.get_alert_rule(row_id)
    return None if rule is None else rule["threshold"]


def _slo_definition(row_id: str, version: int) -> SloDefinition:
    return SloDefinition(
        id=row_id, name=f"checkout availability {version}", service_name=f"svc-{row_id}", operation_name="GET /cart",
        slo_type=SloType.AVAILABILITY, target=1 - version / 1000,
    )


async def _slo(row_id: str, version: int) -> None:
    await storage.save_slo(_slo_definition(row_id, version))


async def _read_slo(row_id: str) -> Any:
    slo = await storage.get_slo(row_id)
    return None if slo is None else (slo.name, slo.target)


async def _proposal(row_id: str, version: int) -> None:
    await storage.save_slo_proposal(SloProposal(
        id=row_id, agent_id="slo-agent", service_name=f"svc-{row_id}", operation_name="GET /cart",
        slo_type=SloType.LATENCY, proposed_target=100.0 * version, reasoning=f"reasoning {version}",
        observed_baseline=80.0, headroom_pct=20.0,
    ))


async def _read_proposal(row_id: str) -> Any:
    proposal = await storage.get_slo_proposal(row_id)
    return None if proposal is None else (proposal.proposed_target, proposal.reasoning)


async def _budget(row_id: str, version: int) -> None:
    # The SLO is its own tenant's: tenant B saves only the budget, for tenant A's SLO.
    if version == 1:
        await storage.save_slo(_slo_definition(row_id, 1))
    await storage.save_slo_budget(SloBudget(slo_id=row_id, budget_remaining=1 - version / 10, burn_rate=float(version)))


async def _read_budget(row_id: str) -> Any:
    budget = await storage.get_slo_budget(row_id)
    return None if budget is None else (budget.budget_remaining, budget.burn_rate)


async def _incident(row_id: str, version: int) -> None:
    await storage.save_incident(Incident(
        id=row_id, title=f"outage {version}", severity=Severity.HIGH, service_name=f"svc-{row_id}",
        timeline=[IncidentEvent(timestamp=NOW, source="system", event_type="note", description=f"row {version}")],
    ))


async def _read_incident(row_id: str) -> Any:
    incident = await storage.get_incident(row_id)
    return None if incident is None else (incident.title, [e.description for e in incident.timeline])


async def _classification(row_id: str, version: int) -> None:
    await storage.save_error_classification(
        classification_id=row_id, service_name=f"svc-{row_id}", error_category=f"category {version}",
        last_seen=f"2027-01-0{version}T00:00:00+00:00",
    )


async def _read_classification(row_id: str) -> Any:
    found = [c for c in await storage.get_error_classifications(f"svc-{row_id}") if c["id"] == row_id]
    return None if not found else (found[0]["error_category"], found[0]["last_seen"], found[0]["occurrence_count"])


SAVES = {
    "channel": Save("notification_channels", _channel, _read_channel),
    "approval": Save("approvals", _approval, _read_approval),
    "alert_rule": Save("alert_rules", _alert_rule, _read_alert_rule),
    "slo": Save("slos", _slo, _read_slo),
    "slo_proposal": Save("slo_proposals", _proposal, _read_proposal),
    "slo_budget": Save("slo_budgets", _budget, _read_budget),
    "incident": Save("incidents", _incident, _read_incident),
    "error_classification": Save("error_classifications", _classification, _read_classification),
}


async def _rows_in(table: str, tenant: str, row_id: str) -> int:
    """Rows with this id that the tenant holds, in the table and (for an incident) its timeline."""
    if table == "slo_budgets":
        return 0  # a budget has no tenant of its own: it is its SLO's, read through it
    sql = f"SELECT COUNT(*) FROM {table} WHERE tenant_id = ? AND id = ?"
    async with storage.db.execute(sql, (tenant, row_id)) as cur:
        count = (await cur.fetchone())[0]
    if table == "incidents":
        async with storage.db.execute(
            "SELECT COUNT(*) FROM incident_events WHERE tenant_id = ? AND incident_id = ?", (tenant, row_id),
        ) as cur:
            count += (await cur.fetchone())[0]
    return count


@pytest.mark.parametrize("kind", sorted(SAVES))
async def test_a_save_with_another_tenants_id_raises_and_leaves_its_row(isolated_test_tenant, kind):
    save, row_id = SAVES[kind], str(uuid.uuid4())
    theirs, mine = f"test_{uuid.uuid4().hex}", isolated_test_tenant
    set_tenant_id(theirs)
    await save.save(row_id, 1)
    before = await save.read(row_id)
    assert before is not None

    set_tenant_id(mine)
    with pytest.raises(AnotherTenantsRowError) as raised:
        await save.save(row_id, 2)

    assert (raised.value.table, raised.value.row_id) == (save.table, row_id)
    assert await save.read(row_id) is None
    assert await _rows_in(save.table, mine, row_id) == 0
    set_tenant_id(theirs)
    assert await save.read(row_id) == before
    set_tenant_id(mine)


@pytest.mark.parametrize("kind", sorted(SAVES))
async def test_a_save_of_the_tenants_own_row_still_updates_it(isolated_test_tenant, kind):
    save, row_id = SAVES[kind], str(uuid.uuid4())
    await save.save(row_id, 1)
    first = await save.read(row_id)

    await save.save(row_id, 3)

    again = await save.read(row_id)
    assert again is not None and again != first


async def test_a_budget_for_another_tenants_slo_is_refused_before_it_has_one(isolated_test_tenant):
    """slo_budgets has no tenant column: a first budget for another tenant's SLO would be an insert, not an update."""
    theirs, mine, slo_id = f"test_{uuid.uuid4().hex}", isolated_test_tenant, str(uuid.uuid4())
    set_tenant_id(theirs)
    await storage.save_slo(_slo_definition(slo_id, 1))

    set_tenant_id(mine)
    with pytest.raises(AnotherTenantsRowError):
        await storage.save_slo_budget(SloBudget(slo_id=slo_id, budget_remaining=0.1, burn_rate=9.0))

    set_tenant_id(theirs)
    assert await storage.get_slo_budget(slo_id) is None
    set_tenant_id(mine)


async def test_a_save_that_writes_nothing_for_its_own_reason_still_returns(isolated_test_tenant):
    """A removed SLO's save writes nothing, as before, and isn't taken for another tenant's row."""
    slo = _slo_definition(str(uuid.uuid4()), 1)
    await storage.save_slo(slo)
    audit = AuditEntry(id=str(uuid.uuid4()), agent_id="ops", action_type="remove_slo", description="removed", status="executed")
    assert await storage.remove_slo(slo.id, "ops", audit) is not None

    await storage.save_slo(slo.model_copy(update={"target": 0.9}))
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.2, burn_rate=4.0))

    assert await storage.get_slo(slo.id) is None
    assert (await storage.get_removed_slo(slo.id)).target == slo.target
