"""A proposal's card and Change target read one budget over one span, whatever corrections the
operation's other SLOs have. On the memory, Postgres and ClickHouse stores.

    card           reads.baseline_counts ─▶ share, budget left, risk word, the reason's budget sentence
    Change target  POST /api/slos/preview, a new SLO with no correction windows
        └─▶ both count every request the operation served, from its first request on

The SLO an accept creates starts with no correction windows, and a correction belongs to the SLO it
was added on, not to the operation. So the card says what accepting gives you.

    20,000 requests, 10 failed, 3 days ago; then 2,000, 40 failed, 6 hours ago, inside a correction on
    another SLO of the operation. At 99.9% 22,000 requests allow 22 failed, and 50 spend it all: 0% left,
    Risky beside Breached. The card read 20,000 and 10 (the burst taken out), 50% left and Roomy.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from ulid import ULID

from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import (
    CorrectionWindow,
    ProposalRisk,
    SloProposal,
    SloType,
    budget_left_rounded_down,
)
from agenttel_server.models.telemetry_store import OperationKey
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo import reads
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.memory import MemoryTelemetryStore
from agenttel_server.platform.telemetry_store.postgres import PostgresTelemetryStore
from tests.sli_traffic import save_slo, write_traffic

SERVICE, OPERATION, ELSEWHERE = "share-svc", "POST /orders", "GET /orders"
KEY = OperationKey(SERVICE, OPERATION)
TARGET = 0.999
PREVIEW = {"service_name": SERVICE, "operation_name": OPERATION, "slo_type": "availability", "target": TARGET, "window_days": 30}
SPENT = "99.9% leaves 0% of the budget over the last 3 days, so staying at that rate would turn the zone red."


@pytest.fixture(params=["memory", "postgres", "clickhouse"])
def on(request):
    if request.param == "memory":
        store = MemoryTelemetryStore()
    elif request.param == "postgres":
        store = PostgresTelemetryStore(request.getfixturevalue("_pg_storage"), build_index=False)
    else:
        store = request.getfixturevalue("clickhouse_store")
    previous = telemetry_store.backend
    telemetry_store.set_backend(store)
    yield store
    telemetry_store.set_backend(previous)


async def _traffic(store, now: datetime) -> datetime:
    """The operation's 22,000 requests, and when its burst of 2,000 (40 failed) came."""
    await storage.save_service(Service(name=SERVICE, first_seen=now - timedelta(days=4), last_seen=now))
    for operation in (OPERATION, ELSEWHERE):
        await storage.save_operation(Operation(name=operation, service_name=SERVICE, last_seen=now))
    await write_traffic(store, SERVICE, OPERATION, requests=20_000, errors=10, at=now - timedelta(days=3))
    burst = now - timedelta(hours=6)
    await write_traffic(store, SERVICE, OPERATION, requests=2_000, errors=40, at=burst)
    return burst


async def _correct(slo_id: str, burst: datetime) -> None:
    await storage.create_correction_window(CorrectionWindow(
        id=str(uuid.uuid4()), slo_id=slo_id, start=burst - timedelta(minutes=5), end=burst + timedelta(minutes=5),
        reason="planned failover",
    ))


def _card(counts, now: datetime) -> dict:
    """The agent's new card at 99.9% on these counts, as reason() makes it."""
    return SloAgent()._with_evidence(
        {"service": SERVICE, "operation": OPERATION, "type": "availability", "target": TARGET, "baseline": 0.9995, "reasoning": "r"},
        {"baseline_error_rate": 0.0005, "history_start": (now - timedelta(days=3)).isoformat()}, {}, counts, now,
    )


async def _preview(client, **fields) -> dict:
    response = await client.post("/api/slos/preview", json={**PREVIEW, **fields})
    assert response.status_code == 200, response.text
    return response.json()["data"]


@pytest.mark.parametrize("held_by", [SloType.LATENCY, SloType.AVAILABILITY])
async def test_a_correction_on_another_slo_of_the_operation_moves_neither(client, on, held_by):
    """The bug's case: the operation's latency SLO holds the correction. Or a person's availability SLO
    on it, set while the card waits: it's still another SLO's, and the card's SLO would have none."""
    now = datetime.now(timezone.utc)
    burst = await _traffic(on, now)
    other = await save_slo(held_by, 250.0 if held_by == SloType.LATENCY else 0.99, service=SERVICE, operation=OPERATION)
    await _correct(other.id, burst)

    read_at = datetime.now(timezone.utc)
    window = (await reads.baseline_counts(get_tenant_id(), [KEY], read_at))[KEY]
    card = _card({KEY: window}, read_at)
    preview = await _preview(client)

    assert (window.total, window.errors) == (preview["total"], preview["bad"]) == (22_000, 50)
    assert datetime.fromisoformat(preview["covered_from"]) == window.start
    assert budget_left_rounded_down(card["observed_share"], TARGET) == preview["budget_remaining"] == 0.0
    assert (card["risk"], preview["status"]) == (ProposalRisk.RISKY.value, "breached")
    assert card["reasoning"] == f"r {SPENT}"


async def test_control_a_correction_on_another_operations_slo(client, on):
    """As before this change: an SLO of another operation never counted for either."""
    now = datetime.now(timezone.utc)
    burst = await _traffic(on, now)
    await _correct((await save_slo(SloType.LATENCY, 250.0, service=SERVICE, operation=ELSEWHERE)).id, burst)

    window = (await reads.baseline_counts(get_tenant_id(), [KEY], datetime.now(timezone.utc)))[KEY]
    preview = await _preview(client)

    assert (window.total, window.errors) == (preview["total"], preview["bad"]) == (22_000, 50)


async def test_a_person_editing_the_cards_target_reads_what_change_target_reads(client, on):
    """PATCH reads the share again at once (api/slos.py _reassess), and Change target's preview at the
    same target agrees with it: 99.7% allows 66 failed of 22,000, so 50 leave 24%, Tight. With the
    burst taken out it read 10 failed of 20,000, 83% left and Roomy."""
    now = datetime.now(timezone.utc)
    burst = await _traffic(on, now)
    await _correct((await save_slo(SloType.LATENCY, 250.0, service=SERVICE, operation=OPERATION)).id, burst)
    card = SloProposal(
        id=str(ULID()), agent_id="slo-agent", service_name=SERVICE, operation_name=OPERATION, slo_type=SloType.AVAILABILITY,
        proposed_target=TARGET, reasoning="Based on it.", observed_baseline=0.9995, headroom_pct=0.05,
        created_at=now - timedelta(hours=5), provisional=False, data_hours=72.0, met_pct=100.0, risk=ProposalRisk.ROOMY,
    )
    await storage.save_slo_proposal(card)

    edited = await client.patch(f"/api/slos/proposals/{card.id}", json={"proposed_target": 0.997})
    preview = await _preview(client, target=0.997)

    assert edited.status_code == 200, edited.text
    data = edited.json()["data"]
    assert data["observed_share"] == pytest.approx(1 - 50 / 22_000)
    assert data["observed_budget_left"] == 0.24
    assert preview["budget_remaining"] == pytest.approx(1 - 50 / 66, abs=1e-4)  # served to 4 places
    assert data["risk"] == ProposalRisk.TIGHT.value
    assert datetime.fromisoformat(data["observed_share_from"]) == datetime.fromisoformat(preview["covered_from"])
