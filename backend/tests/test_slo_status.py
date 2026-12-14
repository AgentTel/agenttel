"""One status for every screen, served by the API.

    budget + firing burn alerts ──▶ slo_status ──▶ healthy · at_risk · breached · warming_up · no_data
    saved row ──▶ status_since kept while the status holds

Before, each screen made up its own word from its own thresholds: the same budget read
"comfortable" on Home, "Warning" on the agent page and "Healthy" on the SLO list.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.data.storage import storage
from agenttel_server.models.service import Service
from agenttel_server.models.slo import SloBudget, SloDefinition, SloType
from agenttel_server.platform.benchmarks import BURN_RATE_ALERT_WINDOWS
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.measure import measure_slos
from agenttel_server.platform.slo.status import (
    slice_status,
    slo_status,
    worst,
)
from agenttel_server.platform.slo.windows import Counts
from agenttel_server.platform.telemetry_store.series import MINUTE, floor_to
from tests.sli_traffic import OPERATION, write_traffic


def _ago(**delta) -> datetime:
    return datetime.now(timezone.utc) - timedelta(**delta)


async def _slo(
    slo_type: SloType = SloType.AVAILABILITY, target: float = 0.999, first_seen: datetime | None = None,
) -> SloDefinition:
    service = f"svc-{uuid.uuid4().hex[:8]}"
    await storage.save_service(Service(name=service, first_seen=first_seen or _ago(days=30), last_seen=_ago(minutes=1)))
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{service}-{slo_type.value}", service_name=service,
        operation_name=OPERATION, slo_type=slo_type, target=target,
    )
    await storage.save_slo(slo)
    return slo


# --- the rule ---------------------------------------------------------------------------------


@pytest.mark.parametrize(("budget", "alerts", "status"), [
    (SloBudget(slo_id="s", budget_remaining=1.0, burn_rate=0.0, has_data=False), [], "no_data"),
    (SloBudget(slo_id="s", budget_remaining=0.0, burn_rate=9.0, warming_up=True), [], "warming_up"),
    (SloBudget(slo_id="s", budget_remaining=0.0, burn_rate=9.0, warming_up=True), [{}], "at_risk"),
    (SloBudget(slo_id="s", budget_remaining=0.0, burn_rate=2.0), [], "breached"),
    (SloBudget(slo_id="s", budget_remaining=0.0, burn_rate=2.0, low_traffic=True), [], "at_risk"),
    (SloBudget(slo_id="s", budget_remaining=0.9, burn_rate=20.0), [{"severity": "critical"}], "at_risk"),
    (SloBudget(slo_id="s", budget_remaining=0.25, burn_rate=0.5), [], "at_risk"),
    (SloBudget(slo_id="s", budget_remaining=0.251, burn_rate=0.5), [], "healthy"),
])
def test_the_status_rule_in_order(budget, alerts, status):
    assert slo_status(budget, alerts) == status


def test_slices_and_the_worst_of_several():
    target = 0.999  # 0.1% allowed
    assert slice_status(Counts(10_000, 10), target) == "healthy"  # 1x
    assert slice_status(Counts(10_000, 100), target) == "at_risk"  # 10x
    assert slice_status(Counts(10_000, 101), target) == "breached"
    assert slice_status(Counts(0, 0), target) == "no_data"
    assert worst(["healthy", "warming_up", "at_risk"]) == "at_risk"
    assert worst(["no_data", "healthy"]) == "healthy"  # a quiet SLO doesn't hide a measured one
    assert worst([]) is None


def test_the_four_workbook_burn_windows():
    rows = {(w["long_window_hours"], w["short_window_minutes"]): w["burn_rate"] for w in BURN_RATE_ALERT_WINDOWS}
    assert rows == {(1, 5): 14.4, (6, 30): 6.0, (24, 120): 3.0, (72, 360): 1.0}


# --- measured ---------------------------------------------------------------------------------


async def test_a_healthy_slo_says_why_and_how_long_it_lasts(memory_telemetry_store):
    slo = await _slo()
    await write_traffic(memory_telemetry_store, slo.service_name, OPERATION, requests=100_000, errors=20, at=_ago(days=3))
    await write_traffic(memory_telemetry_store, slo.service_name, OPERATION, requests=1000, at=_ago(minutes=5))

    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget

    assert (budget.status, budget.status_reason, budget.firing_alert) == ("healthy", "within_target", None)
    assert budget.sli == pytest.approx(1 - 20 / 101_000, abs=1e-6)
    assert budget.p99_ms is None
    assert budget.status_since == budget.computed_at


async def test_a_firing_burn_alert_puts_an_slo_at_risk(memory_telemetry_store):
    """Plenty of budget left over the window, but the last hour burns at 50x."""
    slo = await _slo()
    await write_traffic(memory_telemetry_store, slo.service_name, OPERATION, requests=1_000_000, at=_ago(days=3))
    await write_traffic(memory_telemetry_store, slo.service_name, OPERATION, requests=1000, errors=50, at=_ago(minutes=3))

    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget

    assert budget.budget_remaining > 0.9
    assert (budget.status, budget.status_reason) == ("at_risk", "alert_firing")
    assert budget.firing_alert["severity"] == "critical" and budget.firing_alert["long_window_hours"] == 1
    assert budget.exhaustion_hours is not None and budget.exhaustion_hours < 24 * 30


async def test_a_new_operation_warms_up_until_a_day_after_its_first_request(memory_telemetry_store):
    slo = await _slo(first_seen=_ago(hours=5))  # its service is older: not the SLO's clock
    first = _ago(minutes=11)  # under the 15 minutes a real outage can fire on
    await write_traffic(memory_telemetry_store, slo.service_name, OPERATION, requests=1000, errors=500, at=first)

    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget

    assert (budget.status, budget.status_reason, budget.firing_alert) == ("warming_up", "warming_up", None)
    assert budget.warming_up_until == floor_to(first, MINUTE) + timedelta(hours=24) == budget.covered_from + timedelta(hours=24)


async def test_a_burn_alert_firing_while_warming_up_is_at_risk_and_keeps_the_flag(memory_telemetry_store):
    slo = await _slo(first_seen=_ago(hours=3))
    await write_traffic(memory_telemetry_store, slo.service_name, OPERATION, requests=1000, at=_ago(minutes=179))
    await write_traffic(memory_telemetry_store, slo.service_name, OPERATION, requests=1000, errors=500, at=_ago(minutes=3))

    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget

    assert budget.warming_up
    assert (budget.status, budget.status_reason) == ("at_risk", "alert_firing")
    assert budget.firing_alert is not None


async def test_no_requests_measure_nothing(memory_telemetry_store):
    slo = await _slo()

    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget

    assert (budget.status, budget.status_reason) == ("no_data", "no_requests")
    assert (budget.sli, budget.p99_ms, budget.exhaustion_hours) == (None, None, None)  # never 0


async def test_a_latency_slo_reports_its_share_and_its_p99(memory_telemetry_store):
    slo = await _slo(SloType.LATENCY, target=200.0)
    await write_traffic(memory_telemetry_store, slo.service_name, OPERATION, requests=1000, latency_ms=150.0,
                        at=_ago(days=2))
    await write_traffic(memory_telemetry_store, slo.service_name, OPERATION, requests=1000, latency_ms=150.0,
                        at=_ago(minutes=3))

    budget = (await measure_slos(get_tenant_id(), [slo]))[slo.id].budget

    assert budget.status == "healthy" and budget.sli == 1.0
    assert budget.p99_ms == pytest.approx(150.0, rel=0.05)


# --- saved and served -------------------------------------------------------------------------


async def test_status_since_holds_while_the_status_does():
    slo = await _slo()
    t0 = _ago(hours=5)
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.6, burn_rate=0.5, computed_at=t0))
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.5, burn_rate=0.7, computed_at=_ago(hours=1)))
    assert (await storage.get_slo_budget(slo.id)).status_since == t0

    changed = _ago(minutes=1)
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.1, burn_rate=3.0, computed_at=changed))
    saved = await storage.get_slo_budget(slo.id)
    assert (saved.status, saved.status_since) == ("at_risk", changed)


async def test_the_api_serves_the_status(client, memory_telemetry_store):
    slo = await _slo()
    await write_traffic(memory_telemetry_store, slo.service_name, OPERATION, requests=1_000_000, at=_ago(days=3))
    await write_traffic(memory_telemetry_store, slo.service_name, OPERATION, requests=1000, errors=50, at=_ago(minutes=3))
    await storage.save_slo_budget((await measure_slos(get_tenant_id(), [slo]))[slo.id].budget)

    row = next(r for r in (await client.get("/api/slos")).json()["data"] if r["id"] == slo.id)
    budget = (await client.get(f"/api/slos/{slo.id}/budget")).json()["data"]["budget"]

    assert (row["budget_status"], row["budget_status_reason"]) == ("at_risk", "alert_firing")
    assert row["budget_status_since"] is not None and row["budget_sli"] > 0.99
    assert budget["status"] == "at_risk" and budget["firing_alert"]["threshold"] == 14.4
