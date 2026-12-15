"""Service edges from traces into the topology: the derive pass and the API.

The store's rule (which spans make an edge) is in tests/telemetry_store/test_contract.py.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

from httpx import AsyncClient

from agenttel_server.data.storage import storage
from agenttel_server.models.service import Dependency, Service
from agenttel_server.models.telemetry_store import ServiceEdge, SpanRecord
from agenttel_server.platform.telemetry.derive import EDGE_LAG, EDGE_WINDOW, DerivePass


def _service() -> str:
    return f"svc-{uuid.uuid4().hex[:6]}"


def _span(service: str, kind: str, end: datetime, *, duration_ms: float = 20.0, trace_id: str = "",
          parent: str = "", error: bool = False, attributes: dict | None = None) -> SpanRecord:
    return SpanRecord(
        trace_id=trace_id or uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], parent_span_id=parent,
        service_name=service, operation_name="GET /x", span_kind=kind,
        start_time=end - timedelta(milliseconds=duration_ms), end_time=end, duration_ms=duration_ms,
        is_error=error, status_code=2 if error else 1, attributes=attributes or {},
    )


async def _traffic(store, tenant: str, caller: str, callee: str, calls: int, *, errors: int = 0) -> None:
    """``calls`` CLIENT spans in ``caller`` with SERVER children in ``callee``, inside the edge window."""
    end = datetime.now(timezone.utc) - EDGE_LAG - timedelta(minutes=1)
    spans = []
    for i in range(calls):
        client = _span(caller, "CLIENT", end - timedelta(seconds=i), duration_ms=40.0)
        server = _span(callee, "SERVER", client.end_time - timedelta(milliseconds=1), trace_id=client.trace_id,
                       parent=client.span_id, error=i < errors)
        spans += [client, server]
    spans.append(_span(caller, "CLIENT", end, attributes={"db.system": "postgresql", "db.namespace": "orders"}))
    await store.write_spans(tenant, spans)


async def test_the_derive_pass_writes_measured_edges(memory_telemetry_store, isolated_test_tenant):
    caller, callee = _service(), _service()
    await storage.save_service(Service(name=caller))
    await _traffic(memory_telemetry_store, isolated_test_tenant, caller, callee, 30, errors=3)

    await DerivePass().derive_edges(isolated_test_tenant)

    deps = {d.target: d for d in (await storage.get_service(caller)).dependencies}
    edge = deps[callee]
    assert (edge.kind, edge.calls, edge.errors, edge.window_seconds) == ("service", 30.0, 3.0, EDGE_WINDOW.total_seconds())
    assert edge.p50_ms is not None and edge.measured_at is not None
    assert (deps["orders"].kind, deps["orders"].calls) == ("database", 1.0)


async def test_the_sdks_declared_values_and_the_measured_ones_never_overwrite_each_other(
    memory_telemetry_store, isolated_test_tenant,
):
    caller, callee = _service(), _service()
    await storage.save_service(Service(name=caller, dependencies=[
        Dependency(source=caller, target=callee, avg_latency_ms=12.0, error_rate=0.01),
    ]))
    await _traffic(memory_telemetry_store, isolated_test_tenant, caller, callee, 5)
    await DerivePass().derive_edges(isolated_test_tenant)

    service = await storage.get_service(caller)
    await storage.save_service(service)  # the derive pass's SDK write, as every pass does

    [edge] = [d for d in (await storage.get_service(caller)).dependencies if d.target == callee]
    assert (edge.avg_latency_ms, edge.error_rate) == (12.0, 0.01)  # declared, untouched
    assert edge.calls == 5.0  # measured, untouched


async def test_the_topology_shows_measured_traffic(client: AsyncClient, memory_telemetry_store, isolated_test_tenant):
    caller, callee = _service(), _service()
    for name in (caller, callee):
        await storage.save_service(Service(name=name))
    await _traffic(memory_telemetry_store, isolated_test_tenant, caller, callee, 60, errors=6)
    await DerivePass().derive_edges(isolated_test_tenant)

    data = (await client.get("/api/topology")).json()["data"]

    edge = next(e for e in data["edges"] if (e["source"], e["target"]) == (caller, callee))
    assert edge["requests_per_second"] == round(60 / EDGE_WINDOW.total_seconds(), 2)
    assert edge["error_rate"] == 0.1 and edge["has_regression"] is True
    assert 38 <= edge["p50_latency_ms"] <= 42  # the client spans' 40 ms
    assert edge["requests"] == 60.0
    nodes = {n["id"]: n for n in data["nodes"]}
    assert nodes["orders"]["kind"] == "database" and nodes[callee]["kind"] == "service"


async def test_an_edge_says_how_many_calls_its_window_held(client: AsyncClient, memory_telemetry_store, isolated_test_tenant):
    """One call is a count, not a rate: the edge carries how many calls its window held."""
    caller, callee = _service(), _service()
    for name in (caller, callee):
        await storage.save_service(Service(name=name))
    await _traffic(memory_telemetry_store, isolated_test_tenant, caller, callee, 1, errors=1)
    await DerivePass().derive_edges(isolated_test_tenant)

    data = (await client.get("/api/topology")).json()["data"]

    edge = next(e for e in data["edges"] if (e["source"], e["target"]) == (caller, callee))
    assert (edge["requests"], edge["error_rate"]) == (1.0, 1.0)
    detail = (await client.get(f"/api/topology/edge/{caller}/{callee}")).json()["data"]
    assert detail["requests"] == 1.0


async def test_an_edge_not_measured_lately_shows_the_declared_values(client: AsyncClient, isolated_test_tenant):
    caller, callee = _service(), _service()
    await storage.save_service(Service(name=caller, dependencies=[
        Dependency(source=caller, target=callee, avg_latency_ms=12.0, error_rate=0.01),
    ]))
    await storage.save_service(Service(name=callee))
    await storage.save_measured_dependencies(  # measured an hour ago, nothing since
        [ServiceEdge(source=caller, target=callee, calls=100.0, errors=0.0, latency_p50_ms=5.0, latency_p99_ms=9.0)],
        measured_at=datetime.now(timezone.utc) - timedelta(hours=1), window_seconds=300.0,
    )

    data = (await client.get("/api/topology")).json()["data"]

    edge = next(e for e in data["edges"] if (e["source"], e["target"]) == (caller, callee))
    assert (edge["requests_per_second"], edge["error_rate"], edge["p99_latency_ms"]) == (0.0, 0.01, 12.0)
    assert edge["requests"] is None  # no calls measured lately: no count


async def _measured_only(caller: str, target: str, ago: timedelta) -> None:
    await storage.save_measured_dependencies(
        [ServiceEdge(source=caller, target=target, kind="database", calls=10.0, errors=0.0,
                     latency_p50_ms=5.0, latency_p99_ms=9.0)],
        measured_at=datetime.now(timezone.utc) - ago, window_seconds=300.0,
    )


async def test_an_edge_only_measured_leaves_the_map_a_day_after_its_last_call(client: AsyncClient, isolated_test_tenant):
    caller = _service()
    await storage.save_service(Service(name=caller))
    await _measured_only(caller, "old-db", timedelta(hours=25))
    await _measured_only(caller, "new-db", timedelta(minutes=5))

    data = (await client.get("/api/topology")).json()["data"]

    targets = {e["target"] for e in data["edges"] if e["source"] == caller}
    assert targets == {"new-db"}
    assert "old-db" not in {n["id"] for n in data["nodes"]}
    assert (await client.get(f"/api/topology/edge/{caller}/old-db")).status_code == 404
    assert (await client.get(f"/api/topology/edge/{caller}/new-db")).status_code == 200


async def test_an_edge_the_sdk_declares_stays_declared_and_a_measured_one_doesnt_become_so(isolated_test_tenant):
    caller = _service()
    await storage.save_service(Service(name=caller))
    await _measured_only(caller, "measured-db", timedelta(minutes=5))
    await _measured_only(caller, "declared-later", timedelta(minutes=5))

    service = await storage.get_service(caller)  # loads the measured-only edges too
    await storage.save_service(service)  # a save that doesn't declare them keeps them undeclared
    service.dependencies.append(Dependency(source=caller, target="declared-later"))  # the SDK names it
    await storage.save_service(service)

    deps = {d.target: d.declared for d in (await storage.get_service(caller)).dependencies}
    assert deps == {"measured-db": False, "declared-later": True}


async def test_each_edge_says_whether_traces_show_it_and_whether_the_sdk_declared_it(
    client: AsyncClient, isolated_test_tenant,
):
    caller = _service()
    await storage.save_service(Service(name=caller, dependencies=[
        Dependency(source=caller, target="declared-db"),  # never measured
        Dependency(source=caller, target="quiet-db"),  # measured an hour ago
    ]))
    await _measured_only(caller, "quiet-db", timedelta(hours=1))
    await _measured_only(caller, "busy-db", timedelta(minutes=5))

    data = (await client.get("/api/topology")).json()["data"]

    edges = {e["target"]: e for e in data["edges"] if e["source"] == caller}
    flags = {t: (e["seen"], e["declared"], e["last_seen"] is not None) for t, e in edges.items()}
    assert flags == {
        "declared-db": (False, True, False),
        "quiet-db": (False, True, True),
        "busy-db": (True, False, True),
    }
    last_seen = datetime.fromisoformat(edges["busy-db"]["last_seen"].replace("Z", "+00:00"))
    assert timedelta(minutes=4) < datetime.now(timezone.utc) - last_seen < timedelta(minutes=6)
    detail = (await client.get(f"/api/topology/edge/{caller}/busy-db")).json()["data"]
    assert (detail["seen"], detail["declared"], detail["last_seen"]) == (True, False, edges["busy-db"]["last_seen"])
