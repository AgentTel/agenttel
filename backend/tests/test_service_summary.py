"""One summary per service on every page.

The Services list, a service's page, Topology and the Report each computed a service's
numbers their own way: three readings for one service, and a 5-minute snapshot labelled
as nothing. Now they all read ``platform/service_summary.py``.

    status ──────────▶ the worst saved SLO status, or no_slo          (service_status)
    status_since ────▶ recorded by the worker on a change, never by a GET
    numbers ─────────▶ errors ÷ requests (request-weighted), p50/p99 from the merged histogram
    status history ──▶ per slice, the worst of the SLOs' statuses in it
    range ───────────▶ from/to (ISO or now-<n><m|h|d>) or window; anything else is a 422
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from httpx import AsyncClient

from agenttel_server.data.storage import storage
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloBudget, SloDefinition, SloProposal, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.health import (
    MAX_WITH_FAILURES,
    WEIGHTS,
    ComponentScore,
    HealthScore,
    health_scorer,
)
from agenttel_server.platform.service_summary import (
    MIN_JUDGED_REQUESTS,
    Traffic,
    judged_health,
    record_service_statuses,
    service_status,
    services_traffic,
)
from agenttel_server.platform.slo.status import slo_status
from agenttel_server.platform.telemetry_store import (
    TelemetryQueryLimitError,
    TelemetryStoreUnavailableError,
)
from agenttel_server.platform.telemetry_store.series import MINUTE, floor_to
from agenttel_server.platform.time_range import TimeRangeError, parse_time_range
from tests.sli_traffic import OPERATION, save_slo, seed_operation, write_history, write_traffic


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _service(*, first_seen: datetime | None = None) -> str:
    name = f"svc-{uuid.uuid4().hex[:8]}"
    await storage.save_service(Service(
        name=name, tier="critical", first_seen=first_seen or _now() - timedelta(days=30), last_seen=_now(),
    ))
    return name


async def _slo(
    service: str,
    slo_type: SloType = SloType.AVAILABILITY,
    target: float = 0.999,
    *,
    created_at: datetime | None = None,
) -> SloDefinition:
    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{service}-{slo_type.value}", service_name=service,
        operation_name=OPERATION, slo_type=slo_type, target=target,
        created_at=created_at or _now() - timedelta(days=30),
    )
    await storage.save_slo(slo)
    return slo


def _budget(slo_id: str = "slo", remaining: float = 0.8, **extra) -> SloBudget:
    return SloBudget(slo_id=slo_id, budget_remaining=remaining, burn_rate=0.5, **extra)


def _iso(when: datetime) -> str:
    return when.isoformat().replace("+00:00", "Z")


def _hour() -> dict[str, str]:
    """The last whole hour, minute-aligned, so the request rate's denominator is exactly 3600 s."""
    to = floor_to(_now(), MINUTE)
    return {"from": _iso(to - timedelta(hours=1)), "to": _iso(to)}


# --- the status rule --------------------------------------------------------------------------


def test_an_slos_status_follows_the_rule():
    assert slo_status(_budget(has_data=False, remaining=1.0)) == "no_data"
    assert slo_status(_budget(has_data=True, warming_up=True, remaining=0.0)) == "warming_up"
    assert slo_status(_budget(remaining=0.0)) == "breached"
    assert slo_status(_budget(remaining=0.25)) == "at_risk"
    assert slo_status(_budget(remaining=0.9), [{"severity": "warning"}]) == "at_risk"  # a firing burn alert
    assert slo_status(_budget(remaining=0.251)) == "healthy"


def test_a_service_shows_its_worst_slo_and_counts_them():
    slos = [
        SloDefinition(id=f"s{i}", name=f"s{i}", service_name="svc", slo_type=SloType.AVAILABILITY, target=0.99)
        for i in range(4)
    ]
    budgets = {
        "s0": _budget("s0", 0.9),
        "s1": _budget("s1", 0.1),
        "s2": _budget("s2", has_data=True, warming_up=True),
        # s3 has no saved budget: the SLO agent hasn't measured it yet
    }
    assert service_status(slos, budgets) == ("at_risk", {"healthy": 1, "at_risk": 1, "warming_up": 1, "no_data": 1})
    assert service_status(slos[:1], {"s0": _budget("s0", 0.0)})[0] == "breached"


def test_warming_up_and_no_data_rank_below_healthy():
    """A service shows warming_up only while none of its SLOs has a settled status."""
    slos = [
        SloDefinition(id=f"s{i}", name=f"s{i}", service_name="svc", slo_type=SloType.AVAILABILITY, target=0.99)
        for i in range(2)
    ]
    warming = _budget("s0", has_data=True, warming_up=True)
    assert service_status(slos, {"s0": warming, "s1": _budget("s1", 0.9)})[0] == "healthy"
    assert service_status(slos, {"s0": warming})[0] == "warming_up"  # s1: no data
    assert service_status(slos[1:], {})[0] == "no_data"


def test_a_service_without_slos_is_no_slo():
    assert service_status([], {}) == ("no_slo", {})


def test_a_firing_burn_alert_puts_the_service_at_risk():
    """The SLO agent saves each budget's status with its alerts: 90% left, but burning fast."""
    slos = [SloDefinition(id="s0", name="s0", service_name="svc", slo_type=SloType.AVAILABILITY, target=0.999)]
    burning = _budget("s0", 0.9, status="at_risk", status_reason="alert_firing")
    assert service_status(slos, {"s0": burning}) == ("at_risk", {"at_risk": 1})


# --- the numbers --------------------------------------------------------------------------------


async def test_the_error_rate_is_request_weighted(client: AsyncClient, memory_telemetry_store):
    """A busy operation at 1 % and a quiet one at 50 %: 15 / 1010, not the mean of rates (25.5 %)."""
    service = await _service()
    await write_traffic(memory_telemetry_store, service, "GET /busy", requests=1000, errors=10)
    await write_traffic(memory_telemetry_store, service, "GET /quiet", requests=10, errors=5)

    data = (await client.get(f"/api/services/{service}", params=_hour())).json()["data"]

    assert data["error_rate"] == pytest.approx(15 / 1010, rel=1e-4)
    assert data["requests_per_second"] == pytest.approx(1010 / 3600, rel=1e-4)


async def test_p50_and_p99_come_from_the_histograms_over_the_range(client: AsyncClient, memory_telemetry_store):
    service = await _service()
    await write_traffic(memory_telemetry_store, service, "GET /a", requests=900, latency_ms=100.0)
    await write_traffic(memory_telemetry_store, service, "GET /b", requests=100, latency_ms=1000.0)
    # Before the range: slower than anything in it, and left out.
    await write_traffic(memory_telemetry_store, service, "GET /a", requests=1000, latency_ms=5000.0,
                        at=_now() - timedelta(hours=3))

    data = (await client.get(f"/api/services/{service}", params={"window": "1h"})).json()["data"]

    assert data["p50_ms"] == pytest.approx(100.0, rel=0.025)
    assert data["p99_ms"] == pytest.approx(1000.0, rel=0.025)  # merged: a mean of per-op p99s would say 550


async def test_no_requests_in_the_range_is_no_numbers_not_zeros(client: AsyncClient, memory_telemetry_store):
    service = await _service()
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=100, errors=50,
                        at=_now() - timedelta(hours=3))

    data = (await client.get(f"/api/services/{service}", params={"window": "1h"})).json()["data"]

    assert data["requests_per_second"] == 0
    assert data["error_rate"] is None and data["p50_ms"] is None and data["p99_ms"] is None
    assert data["last_seen"] is not None


async def test_a_store_that_cant_answer_gives_unknown_numbers(client: AsyncClient, memory_telemetry_store, monkeypatch):
    service = await _service()
    slo = await _slo(service)
    await storage.save_slo_budget(_budget(slo.id, 0.8))

    async def down(*args, **kwargs):
        raise TelemetryStoreUnavailableError("down")

    monkeypatch.setattr(memory_telemetry_store, "sli_window", down)
    monkeypatch.setattr(memory_telemetry_store, "sli_series", down)

    response = await client.get("/api/services", params={"window": "1h"})
    [listed] = [s for s in response.json()["data"] if s["name"] == service]
    assert response.status_code == 200 and listed["status"] == "healthy"  # from the saved budget
    assert listed["requests_per_second"] is None and listed["error_rate"] is None and listed["p99_ms"] is None
    history = await client.get(f"/api/services/{service}/status-history")
    assert (history.status_code, history.json()["detail"]) == (503, "The telemetry store isn't answering.")


async def test_a_store_that_cant_answer_gives_no_health_score_until_it_answers_again(
    client: AsyncClient, memory_telemetry_store, monkeypatch,
):
    """The health score is worked out from figures read from the store (the worker's derive pass, the SLO agent's
    budgets). While the store can't answer, those figures are old ones, so the summary has no score beside its
    unknown numbers, on the list, the service's page and the map alike; the first read the store answers again
    brings the score back."""
    service = await _service()
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=600, errors=6, latency_ms=80.0)
    params = _hour()

    async def read():
        [listed] = [s for s in (await client.get("/api/services", params=params)).json()["data"] if s["name"] == service]
        page = (await client.get(f"/api/services/{service}", params=params)).json()["data"]
        [node] = [n for n in (await client.get("/api/topology", params=params)).json()["data"]["nodes"] if n["id"] == service]
        return listed, page, node

    listed, page, node = await read()
    assert page["requests_per_second"] is not None and page["health_score"] is not None and page["health_components"]
    assert listed["health_score"] == page["health_score"] == node["health_score"]
    answered = memory_telemetry_store.sli_window

    async def down(*args, **kwargs):
        raise TelemetryStoreUnavailableError("down")

    monkeypatch.setattr(memory_telemetry_store, "sli_window", down)
    listed, page, node = await read()
    assert page["requests_per_second"] is None and page["error_rate"] is None and page["p99_ms"] is None
    assert listed["health_score"] is None and page["health_score"] is None and node["health_score"] is None
    assert listed["health_components"] == page["health_components"] == {}

    monkeypatch.setattr(memory_telemetry_store, "sli_window", answered)
    listed, page, node = await read()
    assert page["requests_per_second"] is not None and page["health_score"] is not None and page["health_components"]
    assert listed["health_score"] == page["health_score"] == node["health_score"]


async def test_a_status_history_read_the_store_refuses_as_too_costly_is_the_query_limits_422(
    client: AsyncClient, memory_telemetry_store, monkeypatch,
):
    """The 503 is sent only when the store doesn't answer: a read it refuses as too costly gets the query limit's
    own 422, as on every route."""
    service = await _service()
    await _slo(service)

    async def too_costly(*args, **kwargs):
        raise TelemetryQueryLimitError("too costly")

    monkeypatch.setattr(memory_telemetry_store, "sli_window", too_costly)
    monkeypatch.setattr(memory_telemetry_store, "sli_series", too_costly)

    history = await client.get(f"/api/services/{service}/status-history")

    assert (history.status_code, history.json()) == (422, {
        "data": None, "error": "Query too expensive for the telemetry store; narrow the time range or filters",
    })


async def test_a_strict_read_raises_when_the_store_cant_answer(memory_telemetry_store, monkeypatch):
    """The Report reads strictly: a 503, never a 200 full of unknown numbers. The other
    views keep the lenient default."""
    service = await _service()
    end = _now()

    numbers, start = await services_traffic(get_tenant_id(), [service], end - timedelta(hours=1), end, now=end, strict=True)
    assert numbers[service].requests_per_second == 0 and start is not None

    async def down(*args, **kwargs):
        raise TelemetryStoreUnavailableError("down")

    monkeypatch.setattr(memory_telemetry_store, "sli_window", down)
    with pytest.raises(TelemetryStoreUnavailableError):
        await services_traffic(get_tenant_id(), [service], end - timedelta(hours=1), end, now=end, strict=True)
    numbers, start = await services_traffic(get_tenant_id(), [service], end - timedelta(hours=1), end, now=end)
    assert (numbers[service].requests_per_second, start) == (None, None)


async def test_the_summary_carries_health_slo_counts_and_pending_proposals(client: AsyncClient, memory_telemetry_store):
    service = await _service()
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=MIN_JUDGED_REQUESTS)  # enough to score
    healthy, low = await _slo(service), await _slo(service, target=0.99)
    await storage.save_slo_budget(_budget(healthy.id, 0.8))
    await storage.save_slo_budget(_budget(low.id, 0.1))
    for status in ("pending", "approved"):
        await storage.save_slo_proposal(SloProposal(
            id=str(uuid.uuid4()), agent_id="slo-agent", service_name=service, operation_name="GET /x",
            slo_type=SloType.AVAILABILITY, proposed_target=0.999, reasoning="r", observed_baseline=0.9995,
            headroom_pct=5.0, status=status,
        ))

    data = (await client.get(f"/api/services/{service}")).json()["data"]

    assert data["status"] == "at_risk"
    assert data["slo_counts"] == {"healthy": 1, "at_risk": 1}
    assert data["pending_proposals"] == 1
    assert set(data["health_components"]) == set(WEIGHTS)
    assert all(c["weight"] == WEIGHTS[name] and 0 <= c["score"] <= 100 for name, c in data["health_components"].items())
    assert data["health_score"] == pytest.approx(
        sum(c["score"] * c["weight"] for c in data["health_components"].values()), abs=0.01,
    )


# --- status_since: written by the worker, never by a read -----------------------------------


async def test_status_since_moves_only_when_the_status_changes():
    service = await _service()
    slo = await _slo(service)
    await storage.save_slo_budget(_budget(slo.id, 0.8))
    t1, t2, t3 = (_now() - timedelta(minutes=m) for m in (30, 20, 10))

    assert service in await record_service_statuses(t1)
    assert service not in await record_service_statuses(t2)  # still healthy
    recorded = await storage.get_service(service)
    assert (recorded.status, recorded.status_since) == ("healthy", t1)

    await storage.save_slo_budget(_budget(slo.id, 0.0))
    assert service in await record_service_statuses(t3)
    recorded = await storage.get_service(service)
    assert (recorded.status, recorded.status_since) == ("breached", t3)


async def test_reads_never_write_the_status(client: AsyncClient, memory_telemetry_store, _pg_storage, monkeypatch):
    service = await _service()
    slo = await _slo(service)
    await storage.save_slo_budget(_budget(slo.id, 0.8))
    since = _now() - timedelta(hours=1)
    await record_service_statuses(since)
    await storage.save_slo_budget(_budget(slo.id, 0.0))  # breached, not yet recorded by the worker

    async def no_writes(*args, **kwargs):
        raise AssertionError("a read recorded a status")

    monkeypatch.setattr(_pg_storage, "record_service_statuses", no_writes)
    for path in ("/api/services", f"/api/services/{service}", f"/api/services/{service}/status-history",
                 "/api/topology", "/api/report"):
        assert (await client.get(path)).status_code == 200, path

    data = (await client.get(f"/api/services/{service}")).json()["data"]
    assert data["status"] == "breached"
    assert data["status_since"] is None  # the change isn't recorded yet, so when it began is unknown
    recorded = await storage.get_service(service)
    assert (recorded.status, recorded.status_since) == ("healthy", since)


async def test_the_slo_agent_records_statuses_after_saving_budgets(heuristic_slo_agent, memory_telemetry_store):
    await seed_operation()
    slo = await save_slo(SloType.AVAILABILITY, 0.99)
    await write_traffic(memory_telemetry_store, slo.service_name, OPERATION, requests=10_000, errors=1)

    await heuristic_slo_agent.observe()
    first = await storage.get_service(slo.service_name)
    await heuristic_slo_agent.observe()
    second = await storage.get_service(slo.service_name)

    assert first.status == "healthy" and first.status_since is not None
    assert second.status_since == first.status_since


# --- one service, four views --------------------------------------------------------------------


async def test_the_list_the_page_topology_and_the_report_agree(client: AsyncClient, memory_telemetry_store):
    service = await _service()
    slo = await _slo(service)
    await storage.save_slo_budget(_budget(slo.id, 0.1))
    await record_service_statuses(_now() - timedelta(minutes=5))
    await write_traffic(memory_telemetry_store, service, "GET /busy", requests=1200, errors=12, latency_ms=80.0)
    await write_traffic(memory_telemetry_store, service, "GET /quiet", requests=30, errors=3, latency_ms=900.0)
    params = _hour()

    [listed] = [s for s in (await client.get("/api/services", params=params)).json()["data"] if s["name"] == service]
    page = (await client.get(f"/api/services/{service}", params=params)).json()["data"]
    topology = (await client.get("/api/topology", params=params)).json()["data"]
    [node] = [n for n in topology["nodes"] if n["id"] == service]
    report = (await client.get("/api/report", params=params)).json()["data"]
    [row] = [r for r in report["services"] if r["name"] == service]

    assert listed["status"] == page["status"] == node["status"] == row["status"] == "at_risk"
    assert listed["status_since"] == page["status_since"] == node["status_since"] == row["status_since"] is not None
    assert listed["requests_per_second"] == page["requests_per_second"] == node["requests_per_second"]
    assert row["requests_per_second"] == listed["requests_per_second"] == pytest.approx(1230 / 3600, rel=1e-4)
    assert listed["error_rate"] == page["error_rate"] == node["error_rate"] == row["error_rate"]
    assert listed["error_rate"] == pytest.approx(15 / 1230, rel=1e-4)
    assert listed["p99_ms"] == page["p99_ms"] == node["p99_latency_ms"] == row["p99_ms"] is not None
    assert listed["p50_ms"] == page["p50_ms"] == row["p50_ms"] is not None
    assert listed["health_score"] == page["health_score"] == node["health_score"]
    assert "health_score" not in row and "health_components" not in row  # the Report has no score
    assert page["health"]["status"] == "at_risk" and page["health"]["avg_error_rate"] == listed["error_rate"]
    assert listed["from"] == page["from"] == row["from"] and listed["to"] == page["to"] == row["to"]
    assert topology["summary"]["status_counts"] == {"at_risk": 1}
    assert row["slo_counts"] == {"at_risk": 1}


# --- health over the range ------------------------------------------------------------------------
#
# The health score is judged against the range's own requests, as the numbers beside it are:
#
#     no requests in the range ───────────────▶ no score (No data), never a healthy one
#     a failed request ───────────────────────▶ the error part no better than errors ÷ requests
#                                                over the range, never 100, and never above the
#                                                whole percentage of its requests that succeeded
#     under MIN_JUDGED_REQUESTS, none failed ─▶ no score: too few requests to judge
#     otherwise ──────────────────────────────▶ the scorer's score, unchanged


async def _listed(client: AsyncClient, service: str) -> dict:
    return next(s for s in (await client.get("/api/services", params=_hour())).json()["data"] if s["name"] == service)


async def _quiet_operation(service: str, *, error_rate: float = 0.0) -> None:
    """The operation as the scorer's snapshot has it: the streaming window hasn't caught up with the range."""
    await storage.save_operation(Operation(
        name=OPERATION, service_name=service, error_rate=error_rate, latency_p99_ms=0.0, last_seen=_now(),
    ))


async def test_one_failed_request_is_scored_and_never_fully_healthy(client: AsyncClient, memory_telemetry_store):
    """One span, failed: 100% errors over one request, while the snapshot hasn't seen it yet. No
    request succeeded, so the score is 0, on the list, the page and the map."""
    failing = await _service()
    await _quiet_operation(failing)
    await write_traffic(memory_telemetry_store, failing, OPERATION, requests=1, errors=1)

    listed = await _listed(client, failing)
    page = (await client.get(f"/api/services/{failing}", params=_hour())).json()["data"]
    nodes = {n["id"]: n for n in (await client.get("/api/topology", params=_hour())).json()["data"]["nodes"]}

    assert listed["requests"] == 1 and listed["error_rate"] == 1.0
    assert listed["health_components"]["error_rate"]["score"] == 0.0
    assert listed["health_score"] == page["health_score"] == nodes[failing]["health_score"] == 0.0


async def test_half_the_range_failing_scores_no_more_than_50(client: AsyncClient, memory_telemetry_store):
    service = await _service()
    await _quiet_operation(service)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=100, errors=50)

    listed = await _listed(client, service)

    assert listed["error_rate"] == 0.5
    assert 0 < listed["health_score"] <= 50.0


async def test_the_snapshots_failures_still_cap_a_range_with_fewer(client: AsyncClient, memory_telemetry_store):
    """The range lowers the score the scorer gives, never raises it: failures the snapshot holds keep
    their cap when the range's are fewer."""
    service = await _service()
    await _quiet_operation(service, error_rate=0.6)  # 40% succeeded in the last minutes
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, errors=10)  # 99% over the range

    listed = await _listed(client, service)

    assert listed["health_score"] == (await health_scorer.compute_score(service)).overall_score == 40.0


async def test_a_busy_healthy_service_keeps_the_scorers_score(client: AsyncClient, memory_telemetry_store):
    busy, failing = await _service(), await _service()
    await write_traffic(memory_telemetry_store, busy, OPERATION, requests=1200)
    await write_traffic(memory_telemetry_store, failing, OPERATION, requests=1, errors=1)

    listed = await _listed(client, busy)
    scored = await health_scorer.compute_score(busy)

    assert listed["requests"] == 1200
    assert listed["health_score"] == scored.overall_score
    assert listed["health_components"] == {n: {"score": c.score, "weight": c.weight} for n, c in scored.components.items()}


async def test_failures_the_snapshot_already_weighs_more_keep_the_scorers_score(
    client: AsyncClient, memory_telemetry_store,
):
    service = await _service()
    await _quiet_operation(service, error_rate=0.01)  # 1% over the last minutes: an error part of 90
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, errors=2)  # 0.2%: 98

    listed = await _listed(client, service)

    assert listed["health_score"] == (await health_scorer.compute_score(service)).overall_score
    assert listed["health_components"]["error_rate"]["score"] == 90.0


async def test_failures_the_snapshot_missed_lower_the_error_part(client: AsyncClient, memory_telemetry_store):
    service = await _service()
    await _quiet_operation(service)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, errors=20)  # 2%: 80

    listed = await _listed(client, service)

    assert listed["health_components"]["error_rate"]["score"] == pytest.approx(80.0)
    assert listed["health_score"] == pytest.approx(100 - 20 * WEIGHTS["error_rate"])


async def test_a_failed_request_at_a_tiny_rate_never_rounds_to_100(client: AsyncClient, memory_telemetry_store):
    service = await _service()
    await _quiet_operation(service)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1_000_000, errors=1)

    listed = await _listed(client, service)

    assert listed["health_score"] == MAX_WITH_FAILURES == 99.0


async def test_no_requests_in_the_range_has_no_score(client: AsyncClient, memory_telemetry_store):
    """A window with no requests is No data: never a score, least of all a healthy one, even when the
    snapshot still remembers failures from before the range."""
    quiet, never = await _service(), await _service()
    await _quiet_operation(quiet, error_rate=1.0)
    await write_traffic(memory_telemetry_store, quiet, OPERATION, requests=1, errors=1, at=_now() - timedelta(hours=3))

    for service in (quiet, never):
        listed = await _listed(client, service)
        page = (await client.get(f"/api/services/{service}", params=_hour())).json()["data"]
        assert (listed["requests"], listed["requests_per_second"]) == (0, 0)
        assert listed["health_score"] is None and listed["health_components"] == {}
        assert page["health_score"] is None and page["health_components"] == {}


async def test_too_few_requests_and_none_failed_has_no_score(client: AsyncClient, memory_telemetry_store):
    few = await _service()
    await write_traffic(memory_telemetry_store, few, OPERATION, requests=3)

    listed = await _listed(client, few)

    assert listed["requests"] == 3
    assert listed["health_score"] is None and listed["health_components"] == {}


async def test_the_judged_requests_threshold_edges(client: AsyncClient, memory_telemetry_store):
    below, at = await _service(), await _service()
    await write_traffic(memory_telemetry_store, below, OPERATION, requests=MIN_JUDGED_REQUESTS - 1)
    await write_traffic(memory_telemetry_store, at, OPERATION, requests=MIN_JUDGED_REQUESTS)

    assert MIN_JUDGED_REQUESTS == 50
    assert (await _listed(client, below))["health_score"] is None
    assert (await _listed(client, at))["health_score"] == (await health_scorer.compute_score(at)).overall_score


def test_the_threshold_reads_whole_requests_as_the_page_shows_them():
    """Sampling weights can sum to a fraction. The count is rounded before it's held against the
    threshold, as the page rounds it, so a score and the figure beside it never disagree."""
    score = HealthScore(
        service_name="svc", overall_score=100.0, status="healthy", computed_at="",
        components={"error_rate": ComponentScore(name="error_rate", score=100.0, weight=WEIGHTS["error_rate"])},
    )

    def clean(requests: float) -> Traffic:
        return Traffic(requests_per_second=requests / 3600, error_rate=0.0, p50_ms=None, p99_ms=None, requests=requests)

    assert judged_health(score, clean(49.4)) is None  # reads "49 requests"
    assert judged_health(score, clean(49.6)) == score  # reads as a rate, as 50 does
    assert judged_health(score, clean(50.0)) == score


async def test_another_tenants_failures_dont_touch_a_services_score(client: AsyncClient, memory_telemetry_store):
    service = await _service()
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=60)
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=5, errors=5, tenant_id="test_elsewhere")

    listed = await _listed(client, service)

    assert (listed["requests"], listed["error_rate"]) == (60, 0)
    assert listed["health_score"] == (await health_scorer.compute_score(service)).overall_score


async def test_the_map_shows_the_lists_score_and_count(client: AsyncClient, memory_telemetry_store):
    failing, quiet = await _service(), await _service()
    await write_traffic(memory_telemetry_store, failing, OPERATION, requests=1, errors=1)
    params = _hour()

    nodes = {n["id"]: n for n in (await client.get("/api/topology", params=params)).json()["data"]["nodes"]}

    for service in (failing, quiet):
        listed = await _listed(client, service)
        assert nodes[service]["health_score"] == listed["health_score"]
        assert nodes[service]["requests"] == listed["requests"]
    assert nodes[quiet]["health_score"] is None and nodes[failing]["requests"] == 1


def test_a_low_volume_slo_failure_needs_attention():
    """Needs attention counts SLOs at risk or breached. A budget spent by too few bad requests to call
    breached reads at_risk, so failures count there however quiet the service."""
    slos = [SloDefinition(id="s0", name="s0", service_name="svc", slo_type=SloType.AVAILABILITY, target=0.999)]
    spent_by_one = _budget("s0", 0.0, low_traffic=True)

    assert service_status(slos, {"s0": spent_by_one}) == ("at_risk", {"at_risk": 1})


# --- the range ------------------------------------------------------------------------------------


def test_relative_and_iso_times_parse():
    now = datetime(2026, 10, 27, 12, 0, tzinfo=timezone.utc)
    r = parse_time_range("now-4h", "now", now=now)
    assert (r.start, r.end, r.window) == (now - timedelta(hours=4), now, None)
    r = parse_time_range("2026-10-27T10:00:00Z", "now-30m", now=now)
    assert (r.start, r.end) == (datetime(2026, 10, 27, 10, tzinfo=timezone.utc), now - timedelta(minutes=30))
    assert parse_time_range("now-90d", None, now=now).start == now - timedelta(days=90)
    assert parse_time_range(window="7d", now=now).start == now - timedelta(days=7)
    default = parse_time_range(now=now)
    assert (default.start, default.end, default.window) == (now - timedelta(hours=1), now, "1h")
    # A client clock a little ahead is read as now.
    assert parse_time_range("now-1h", _iso(now + timedelta(seconds=20)), now=now).end == now


def test_an_endpoint_can_default_to_another_window():
    """The Report's 7 days, from the same parser; the services pages keep the last hour."""
    now = datetime(2026, 10, 27, 12, 0, tzinfo=timezone.utc)
    week = parse_time_range(now=now, default_window="7d")
    assert (week.start, week.end, week.window) == (now - timedelta(days=7), now, "7d")
    assert parse_time_range(to="now-1d", now=now, default_window="7d").start == now - timedelta(days=8)
    assert parse_time_range(to="now-1d", now=now).start == now - timedelta(days=1, hours=1)


@pytest.mark.parametrize("from_, to, window", [
    (None, None, "2h"),  # not a window
    ("now-1h", None, "1h"),  # both
    ("yesterday", None, None),
    ("now-1w", None, None),  # units are m, h, d
    ("now-1h", "now-2h", None),  # from after to
    ("now-91d", None, None),  # over 90 days
    ("now-1h", "2999-01-01T00:00:00Z", None),  # to in the future
])
def test_a_range_the_api_refuses(from_, to, window):
    with pytest.raises(TimeRangeError):
        parse_time_range(from_, to, window)


async def test_bad_ranges_are_422_on_every_view(client: AsyncClient):
    service = await _service()
    for path in ("/api/services", f"/api/services/{service}", f"/api/services/{service}/status-history",
                 "/api/topology", "/api/report"):
        assert (await client.get(path, params={"window": "2h"})).status_code == 422, path
        assert (await client.get(path, params={"from": "now-1h", "to": "now-2h"})).status_code == 422, path
        assert (await client.get(path, params={"from": "now-91d"})).status_code == 422, path
    for slices in (9, 201):
        assert (await client.get(f"/api/services/{service}/status-history", params={"slices": slices})).status_code == 422


async def test_the_range_is_echoed(client: AsyncClient):
    service = await _service()
    default = (await client.get(f"/api/services/{service}")).json()["data"]
    assert default["window"] == "1h"
    start, end = datetime.fromisoformat(default["from"]), datetime.fromisoformat(default["to"])
    assert end - start == timedelta(hours=1)

    asked = (await client.get(f"/api/services/{service}", params={"from": "now-4h", "to": "now"})).json()["data"]
    assert asked["window"] is None
    assert datetime.fromisoformat(asked["to"]) - datetime.fromisoformat(asked["from"]) == timedelta(hours=4)


# --- status history -------------------------------------------------------------------------------


def _six_hours() -> tuple[datetime, datetime]:
    """Six hours ending at a half-hour boundary, so 12 slices are exactly the store's 30-minute buckets."""
    to = floor_to(_now(), timedelta(minutes=30))
    return to - timedelta(hours=6), to


async def _history(client: AsyncClient, service: str, start: datetime, end: datetime, slices: int = 12) -> dict:
    response = await client.get(
        f"/api/services/{service}/status-history", params={"from": _iso(start), "to": _iso(end), "slices": slices},
    )
    assert response.status_code == 200, response.text
    return response.json()["data"]


async def test_each_slice_is_the_burn_in_it_and_no_slo_before_the_first_slo(client: AsyncClient, memory_telemetry_store):
    start, end = _six_hours()
    service = await _service()
    await _slo(service, target=0.999, created_at=start + timedelta(hours=2))
    await write_history(memory_telemetry_store, service)  # past warming up, which counts from its first request
    slice_ = timedelta(minutes=30)

    def mid(k: int) -> datetime:
        return start + k * slice_ + timedelta(minutes=15)

    for k in range(4):  # before the SLO existed: bad traffic, but no SLO to judge it by
        await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, errors=500, at=mid(k))
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, at=mid(4))
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, errors=5, at=mid(5))  # 5x
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, errors=50, at=mid(6))  # 50x
    for k in range(8, 12):  # slice 7: no requests
        await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, at=mid(k))

    data = await _history(client, service, start, end)

    assert [s["status"] for s in data["segments"]] == [
        "no_slo", "no_slo", "no_slo", "no_slo", "healthy", "at_risk", "breached", "no_data",
        "healthy", "healthy", "healthy", "healthy",
    ]
    assert data["summary"] == {
        "breached_pct": 8.3, "at_risk_pct": 8.3, "healthy_pct": 41.7, "warming_up_pct": 0.0,
        "no_data_pct": 8.3, "no_slo_pct": 33.3,
    }
    assert datetime.fromisoformat(data["from"]) == start and datetime.fromisoformat(data["to"]) == end


async def test_a_slice_shows_the_worst_of_the_services_slos(client: AsyncClient, memory_telemetry_store):
    start, end = _six_hours()
    service = await _service()
    await _slo(service, target=0.99)
    await _slo(service, SloType.LATENCY, 200.0)
    await write_history(memory_telemetry_store, service)  # past warming up, which counts from its first request
    at = [start + timedelta(minutes=30 * k + 15) for k in range(3)]
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000, latency_ms=150.0, at=at[0])
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=980, latency_ms=150.0, at=at[1])
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=20, latency_ms=300.0, at=at[1])  # 2x
    await write_traffic(memory_telemetry_store, service, OPERATION, requests=100, latency_ms=500.0, at=at[2])  # 100x

    statuses = [s["status"] for s in (await _history(client, service, start, end))["segments"]]

    assert statuses[:4] == ["healthy", "at_risk", "breached", "no_data"]


async def test_slices_in_the_first_day_of_history_are_warming_up(client: AsyncClient, memory_telemetry_store):
    start, end = _six_hours()
    service = await _service(first_seen=end - timedelta(hours=2))
    await _slo(service, created_at=start - timedelta(days=1))
    for k in (9, 10):
        await write_traffic(memory_telemetry_store, service, OPERATION, requests=1000,
                            at=start + timedelta(minutes=30 * k + 15))

    statuses = [s["status"] for s in (await _history(client, service, start, end))["segments"]]

    assert statuses == ["no_data"] * 9 + ["warming_up", "warming_up", "no_data"]


async def test_slices_tile_the_range(client: AsyncClient, memory_telemetry_store):
    """An unaligned range: the store's buckets, the first and last clipped to it."""
    service = await _service()
    end = _now() - timedelta(seconds=7)
    start = end - timedelta(hours=1)
    for with_slo in (False, True):
        if with_slo:
            await _slo(service)
        segments = (await _history(client, service, start, end, slices=60))["segments"]
        assert 60 <= len(segments) <= 61
        assert datetime.fromisoformat(segments[0]["start"]) == start
        assert datetime.fromisoformat(segments[-1]["end"]) == end
        assert all(a["end"] == b["start"] for a, b in zip(segments, segments[1:]))
        assert {s["status"] for s in segments} == ({"no_data"} if with_slo else {"no_slo"})


async def test_status_history_of_an_unknown_service_is_404(client: AsyncClient):
    assert (await client.get("/api/services/nope/status-history")).status_code == 404
