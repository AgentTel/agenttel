"""A service's Kubernetes and container metrics are stored as k8s metric points, and still read as its metrics.

    k8s_cluster ──┐                           k8s.* or container.* ──▶ k8s metric points ─┐ (service_name kept)
    kubeletstats ─┴─▶ k8sattributes ──▶ /v1/metrics                                        ├─▶ the service's chart
                      (adds service.name)      any other name ──────▶ its metric points ──┘   and latest values

The Collector's k8sattributes processor gives a pod's and a container's metrics a ``service.name``. Their
``k8s.*`` and ``container.*`` gauges and sums are stored once, as k8s metric points, and that service's metric
series (``GET /api/metrics/{service}/timeseries``) and latest values read them beside its own points, under
operation ``""``, as they read them when they were stored as its metric points. A histogram so named on a resource
with a ``service.name`` is the service's own metric. Each case runs on every store (memory, Postgres, ClickHouse)
and twice over: with the streams' state in Redis and in this process's memory. Exports go through the app, as the
Collector sends them.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from urllib.parse import quote

import pytest
from httpx import AsyncClient

from agenttel_server.api import ingest_metrics
from agenttel_server.data.storage import storage
from agenttel_server.models.service import MAX_NAME_CHARS, capped_name
from agenttel_server.models.telemetry_store import K8sMetricQuery, MetricPoint, OperationKey
from agenttel_server.platform import metrics as metrics_module
from agenttel_server.platform.telemetry import derive as derive_module
from agenttel_server.platform.telemetry.derive import derive_pass
from agenttel_server.platform.telemetry_store import memory as memory_module
from agenttel_server.platform.telemetry_store.series import HOUR, MINUTE, floor_to
from tests.kit.otlp_k8s_collector import (
    KUBELET_SCOPE,
    container_resource,
    counter,
    every_minute,
    export,
    gauge,
    nanos,
    pod_resource,
)
from tests.kit.otlp_metrics import cumulative_state  # noqa: F401 - a fixture
from tests.kit.stores import each_store  # noqa: F401 - a fixture
from tests.telemetry_store.test_contract import (  # noqa: F401 - fixtures: a store's clock, late
    late_store_clock,
    store_clock,
)

SERVICE = "checkout"
# The k8s_cluster receiver's exports: three container gauges, a value a minute for three minutes.
CLUSTER_GAUGES = {
    "k8s.container.restarts": [0.0, 1.0, 1.0],
    "k8s.container.ready": [1.0, 0.0, 1.0],
    "k8s.container.memory_limit": [268435456.0] * 3,
}


@pytest.fixture
def now(late_store_clock, monkeypatch) -> datetime:  # noqa: F811
    """The test's now. Ingest, the chart and the derive pass read the stores' clock too, so a point sent at the
    test's now is no point from the future to them."""
    moved = memory_module.datetime  # the stores' clock, as store_clock set it
    monkeypatch.setattr(ingest_metrics, "datetime", moved)
    monkeypatch.setattr(metrics_module, "datetime", moved)
    monkeypatch.setattr(derive_module, "datetime", moved)
    return late_store_clock


async def _send(client: AsyncClient, body: dict, **headers: str) -> dict:
    response = await client.post("/v1/metrics", json=body, headers=headers or None)
    assert response.status_code == 200, response.text
    sent = response.json()
    assert "partialSuccess" not in sent, sent
    return sent["data"]


async def _chart(
    client: AsyncClient, metric: str, start: datetime, end: datetime, *, operation: str | None = None,
    service: str = SERVICE,
) -> tuple[list[tuple], dict]:
    """The chart route's points as (bucket start, value, avg, min, max, sum, count), and its meta."""
    params = {"metric": metric, "start": start.isoformat(), "end": end.isoformat()}
    if operation is not None:
        params["operation"] = operation
    response = await client.get(f"/api/metrics/{quote(service, safe='')}/timeseries", params=params)
    assert response.status_code == 200, response.text
    body = response.json()
    points = [
        (datetime.fromisoformat(p["timestamp"]), p["value"], p["avg"], p["min"], p["max"], p["sum"], p["count"])
        for p in body["data"]
    ]
    return points, body["meta"]


def _one_a_minute(times: list[datetime], values: list[float]) -> list[tuple]:
    """What the chart gives for one point a minute: each point its own bucket."""
    return [(floor_to(at, MINUTE), v, v, v, v, v, 1) for at, v in zip(times, values, strict=True)]


def _window(now: datetime, minutes: int) -> tuple[datetime, datetime]:
    end = floor_to(now, MINUTE)
    return end - timedelta(minutes=minutes), end


def _by_step(sent: list[tuple[datetime, float]], step: int) -> list[tuple]:
    """Points (time, value) as a chart of ``step`` seconds buckets them: (start, count, sum, min, max)."""
    buckets: dict[datetime, list[float]] = {}
    for at, value in sent:
        start = datetime.fromtimestamp(int(at.timestamp()) // step * step, tz=at.tzinfo)
        buckets.setdefault(start, []).append(value)
    return [(b, len(v), sum(v), min(v), max(v)) for b, v in sorted(buckets.items())]


def _buckets(points: list[tuple]) -> list[tuple]:
    return [(at, count, total, low, high) for at, _, _, low, high, total, count in points]


async def test_a_services_chart_shows_its_k8s_cluster_gauges(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """The k8s_cluster receiver's exports on the container's resource with ``service.name`` checkout: the
    service's chart of each gives a point a minute as sent, read from the metric points; for the whole service (no
    operation, ``""`` or ``all``), and not for one of its operations."""
    start, end = _window(now, 6)
    times = every_minute(start + timedelta(minutes=1), 3)
    for n, at in enumerate(times):
        await _send(client, export(
            container_resource(), *(gauge(name, values[n], at=at) for name, values in CLUSTER_GAUGES.items()),
        ))

    for name, values in CLUSTER_GAUGES.items():
        for operation in (None, "", "all"):
            points, meta = await _chart(client, name, start, end, operation=operation)
            assert points == _one_a_minute(times, values), (name, operation)
            assert meta["source"] == "metric_points"
        assert (await _chart(client, name, start, end, operation="GET /cart"))[0] == [], name


async def test_a_services_chart_shows_its_kubeletstats_counter_as_its_increases(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """kubeletstats' pod CPU time, 3 s more each minute for 10 exports from one start, on a pod resource with
    a ``service.name``: the service's chart gives its 9 increases, a point of 3 a minute."""
    start, end = _window(now, 11)
    for n, at in enumerate(every_minute(start + timedelta(seconds=30), 10), start=1):
        await _send(client, export(
            pod_resource(), counter("k8s.pod.cpu.time", 3.0 * n, start=start, at=at, unit="s"), scope=KUBELET_SCOPE,
        ))

    points, _ = await _chart(client, "k8s.pod.cpu.time", start, end)
    assert [(count, total) for *_, total, count in points] == [(1, 3.0)] * 9


async def test_a_services_chart_adds_its_k8s_points_to_those_stored_before(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """``checkout``'s own points of ``k8s.container.restarts`` at t0 and t1, as they were stored before it was a
    k8s metric, and the gauge sent at t1 and t2: each minute counts both kinds."""
    start, end = _window(now, 5)
    t0, t1, t2 = every_minute(start + timedelta(minutes=1), 3)
    await each_store.write_metric_points(isolated_test_tenant, [
        MetricPoint(service_name=SERVICE, metric_name="k8s.container.restarts", timestamp=t0, value=1.0),
        MetricPoint(service_name=SERVICE, metric_name="k8s.container.restarts", timestamp=t1, value=2.0),
    ])
    for at, value in ((t1, 3.0), (t2, 5.0)):
        await _send(client, export(container_resource(), gauge("k8s.container.restarts", value, at=at)))

    points, _ = await _chart(client, "k8s.container.restarts", start, end)
    assert _buckets(points) == [(t0, 1, 1.0, 1.0, 1.0), (t1, 2, 5.0, 2.0, 3.0), (t2, 1, 5.0, 5.0, 5.0)]


async def test_a_services_latest_values_read_its_newest_k8s_points(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """The k8s_cluster receiver's exports: the service's latest values hold each one's newest value under operation
    ``""``, and the derive pass puts them in its snapshot, which ``GET /api/metrics/checkout/`` serves."""
    start, _ = _window(now, 4)
    times = every_minute(start + timedelta(minutes=1), 3)
    for n, at in enumerate(times):
        await _send(client, export(
            container_resource(), *(gauge(name, values[n], at=at) for name, values in CLUSTER_GAUGES.items()),
        ))
    newest = {name: values[-1] for name, values in CLUSTER_GAUGES.items()}

    latest = await each_store.latest_metric_values(isolated_test_tenant, start)
    assert latest.get(OperationKey(SERVICE, "")) == newest

    await derive_pass.derive_tenant(isolated_test_tenant)
    response = await client.get(f"/api/metrics/{SERVICE}/")
    assert response.status_code == 200, response.text
    snapshot = response.json()["data"]
    assert {name: snapshot.get(name) for name in newest} == newest
    stored = await storage.get_metrics(SERVICE, "")
    assert {name: (stored or {}).get(name) for name in newest} == newest


async def test_a_month_long_chart_reads_its_k8s_points_by_the_hour(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """Gauges sent for times 8 to 9 days back, several an hour: a chart from 10 days back reads hours, each
    hour's count, sum, lowest and highest as sent (ClickHouse reads its hourly rollup)."""
    first = floor_to(now - timedelta(days=9), HOUR) + timedelta(minutes=5)
    sent = [(first + timedelta(minutes=20 * n), float(v)) for n, v in enumerate([1.0, 2.5, 4.0, 8.0, 0.5, 16.0])]
    for at, value in sent:
        await _send(client, export(container_resource(), gauge("k8s.container.memory_limit", value, at=at)))

    end = floor_to(now, MINUTE)
    points, meta = await _chart(client, "k8s.container.memory_limit", end - timedelta(days=10), end)
    assert meta["resolution_seconds"] == 3600
    assert _buckets(points) == _by_step(sent, meta["step_seconds"])


async def test_a_resent_export_is_counted_once_on_the_chart(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """One export sent twice as is, as a Collector retries it: the minute chart and the hour chart count each of
    its points once, on every store."""
    start, end = _window(now, 4)
    recent, old = start + timedelta(minutes=1), floor_to(now - timedelta(days=8), HOUR) + timedelta(minutes=10)
    body = export(
        container_resource(),
        gauge("k8s.container.restarts", 2.0, at=recent), gauge("k8s.container.ready", 1.0, at=old),
    )
    for _ in range(2):
        await _send(client, body)

    minutes, _ = await _chart(client, "k8s.container.restarts", start, end)
    assert _buckets(minutes) == [(recent, 1, 2.0, 2.0, 2.0)]
    hours, meta = await _chart(client, "k8s.container.ready", end - timedelta(days=10), end)
    assert meta["resolution_seconds"] == 3600
    assert _buckets(hours) == _by_step([(old, 1.0)], meta["step_seconds"])


async def test_a_long_service_name_charts_under_its_stored_name(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """A ``service.name`` longer than MAX_NAME_CHARS is stored cut (capped_name): its chart under that name shows
    its k8s points, as it shows its own ``orders.placed``."""
    long_name = "checkout-" + "x" * MAX_NAME_CHARS
    start, end = _window(now, 4)
    at = start + timedelta(minutes=1)
    await _send(client, export(
        container_resource() | {"service.name": long_name},
        gauge("k8s.container.restarts", 2.0, at=at), gauge("orders.placed", 7.0, at=at),
    ))

    for name, value in (("k8s.container.restarts", 2.0), ("orders.placed", 7.0)):
        points, _ = await _chart(client, name, start, end, service=capped_name(long_name))
        assert points == _one_a_minute([at], [value]), name


async def test_the_k8s_metric_points_tables_keep_a_service_name(_pg_storage, _clickhouse, clickhouse_store):
    """Postgres' k8s_metric_points, from the storage bootstrap and from Alembic 030, has ``service_name`` and the
    partial index the chart reads by; ClickHouse's has ``service_name``, and a view that adds a service's k8s points
    to the hourly metric rollup, running as its definer as the other views do."""
    from tests.test_k8s_telemetry_schema import TABLES, _revision, _scratch_schema, _sql, _table

    for how in ("bootstrap", "alembic"):
        async with _scratch_schema(_pg_storage) as (conn, name):
            if how == "bootstrap":
                from agenttel_server.platform.storage.postgres import _PG_SCHEMA

                await conn.execute(_PG_SCHEMA)
            else:
                for statement in _sql(_revision(TABLES["k8s_metric_points"]), "upgrade"):
                    await conn.execute(statement)
            columns, indexes = await _table(conn, name, "k8s_metric_points")
        assert columns.get("service_name") == ("text", "NO", "''::text"), how
        index = indexes.get("idx_k8s_metric_points_service", "")
        assert index.endswith(
            "USING btree (tenant_id, service_name, metric_name, recorded_at) WHERE (service_name <> ''::text)",
        ), (how, index)

    from tests.telemetry_store.test_clickhouse_store import TEST_DATABASE, _admin

    admin = await _admin(_clickhouse)
    try:
        column = (await admin.query(
            "SELECT type FROM system.columns WHERE database = {db:String} AND table = 'k8s_metric_points' "
            "AND name = 'service_name'", parameters={"db": TEST_DATABASE},
        )).result_rows
        view = (await admin.query(
            "SELECT create_table_query FROM system.tables WHERE database = {db:String} "
            "AND name = 'k8s_service_metric_points_hour_mv'", parameters={"db": TEST_DATABASE},
        )).result_rows
    finally:
        await admin.close()
    assert column == [("LowCardinality(String)",)]
    assert len(view) == 1, view
    assert f"TO {TEST_DATABASE}.metric_points_hour" in view[0][0]
    assert "SQL SECURITY DEFINER" in view[0][0]


# --- guards ----------------------------------------------------------------------------------------------------


async def test_no_other_services_chart_shows_them(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """k8s points of ``cart``'s container, of a container resource with no ``service.name``, and of ``checkout`` in
    another tenant: none on ``checkout``'s chart or in its latest values here."""
    start, end = _window(now, 4)
    at = start + timedelta(minutes=1)
    name = "k8s.container.restarts"
    await _send(client, export(container_resource() | {"service.name": "cart"}, gauge(name, 1.0, at=at)))
    await _send(client, export(container_resource(service=False, pod="batch-1"), gauge(name, 2.0, at=at)))
    other = f"{isolated_test_tenant}x"
    await _send(client, export(container_resource(), gauge(name, 3.0, at=at)), **{"X-Test-Tenant": other})

    assert (await _chart(client, name, start, end))[0] == []
    assert OperationKey(SERVICE, "") not in await each_store.latest_metric_values(isolated_test_tenant, start)
    found = await each_store.k8s_metric_values(isolated_test_tenant, K8sMetricQuery(start=start, end=end), now=now)
    assert len(found.values) == 2  # both stored here, as k8s series


# --- histograms ------------------------------------------------------------------------------------------------


def _histogram(name: str, *, temporality: int, count: int, total: float, buckets: list[int], at: datetime,
               start: datetime) -> dict:
    """One histogram point with ``http.route`` /cart and method GET, bounds 0.25 and 1 (seconds)."""
    return {"name": name, "unit": "s", "histogram": {"aggregationTemporality": temporality, "dataPoints": [{
        "count": str(count), "sum": total, "bucketCounts": [str(b) for b in buckets], "explicitBounds": [0.25, 1.0],
        "startTimeUnixNano": nanos(start), "timeUnixNano": nanos(at),
        "attributes": [
            {"key": "http.route", "value": {"stringValue": "/cart"}},
            {"key": "http.request.method", "value": {"stringValue": "GET"}},
        ],
    }]}}


async def _figures(store, tenant_id: str, start: datetime, end: datetime, name: str) -> dict[str, list[tuple]]:
    """The service's ``GET /cart`` series of a histogram's count, mean, p50 and p99: (bucket, sum) a minute."""
    found = {}
    for figure in ("count", "mean", "p50", "p99"):
        buckets = await store.metric_series(tenant_id, SERVICE, "GET /cart", f"{name}.{figure}", start, end, MINUTE)
        found[figure] = [(b.start, b.count, pytest.approx(b.sum)) for b in buckets]
    return found


async def test_a_k8s_named_histogram_with_a_service_name_stays_the_services(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """A DELTA ``container.request.duration`` histogram on the container's resource with a ``service.name``: not
    dropped, and the service's count, mean, p50 and p99 under its route, as a service's histogram gives them. A
    cumulative one sent twice gives its interval's figures from the second."""
    start, end = _window(now, 6)
    at = start + timedelta(minutes=1)
    sent = await _send(client, export(container_resource(), _histogram(
        "container.request.duration", temporality=1, count=4, total=2.0, buckets=[1, 2, 1], at=at,
        start=at - timedelta(minutes=1),
    )))
    assert sent["dropped"] == 0
    # 4 requests, 2 s: a mean of 0.5 s; p50 and p99 interpolated in their buckets, in ms.
    assert await _figures(each_store, isolated_test_tenant, start, end, "container.request.duration") == {
        "count": [(at, 1, 4.0)], "mean": [(at, 1, 0.5)], "p50": [(at, 1, 625.0)], "p99": [(at, 1, 1960.0)],
    }

    first, second = start + timedelta(minutes=2), start + timedelta(minutes=3)
    for when, count, total, buckets in ((first, 2, 1.0, [1, 1, 0]), (second, 6, 3.0, [2, 3, 1])):
        sent = await _send(client, export(container_resource(), _histogram(
            "container.wait.duration", temporality=2, count=count, total=total, buckets=buckets, at=when,
            start=start,
        )))
        assert sent["dropped"] == 0
    # The interval's: 4 requests, 2 s, buckets [1, 2, 1], as the DELTA point above.
    assert await _figures(each_store, isolated_test_tenant, start, end, "container.wait.duration") == {
        "count": [(second, 1, 4.0)], "mean": [(second, 1, 0.5)], "p50": [(second, 1, 625.0)],
        "p99": [(second, 1, 1960.0)],
    }


async def test_a_k8s_histogram_with_no_service_name_is_dropped(
    each_store, now, isolated_test_tenant, cumulative_state, client,  # noqa: F811
):
    """The same histogram on a container resource with no ``service.name``: dropped and counted, nothing stored."""
    start, end = _window(now, 4)
    at = start + timedelta(minutes=1)
    sent = await _send(client, export(container_resource(service=False), _histogram(
        "container.request.duration", temporality=1, count=4, total=2.0, buckets=[1, 2, 1], at=at,
        start=at - timedelta(minutes=1),
    )))
    assert (sent["processed"], sent["dropped"]) == (0, 1)
    found = await each_store.k8s_metric_values(isolated_test_tenant, K8sMetricQuery(start=start, end=end), now=now)
    assert found.values == []
    assert await each_store.latest_metric_values(isolated_test_tenant, start) == {}
