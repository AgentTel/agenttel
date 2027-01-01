"""Each k8s event keeps when it first happened, as Kubernetes reports it.

    core/v1 Event ─────────▶ firstTimestamp, else eventTime ────────────┐
    events.k8s.io/v1 Event ─▶ deprecatedFirstTimestamp, else eventTime ─┼─▶ else metadata.creationTimestamp
    k8s_events receiver ───▶ k8s.event.start_time (Go's time.String()) ─┘   else the record's own time

Kubernetes keeps an Event about an hour and updates it in place as it happens again, so an event's observations
only say when it was last seen: its own first time says whether it began before or after something else.
``k8s_events`` gives each event's newest observation with the earliest first time among the observations it
reads. A first time that is missing, isn't a time, is before 1970 (Go's zero time among them) or is after the
record's own time is no first time. Each case runs on every store (memory, Postgres, ClickHouse).
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from httpx import AsyncClient

from agenttel_server.models.telemetry_store import K8sEvent, K8sEventQuery
from agenttel_server.platform.storage.postgres import _PG_SCHEMA
from tests.kit.otlp_k8s_collector import (
    CLUSTER,
    body_record,
    core_event,
    events_v1,
    go_time,
    k8s_events_record,
    logs,
    pulled,
    rfc3339,
    watched,
)
from tests.kit.stores import each_store  # noqa: F401 - a fixture
from tests.test_k8s_telemetry_schema import _revisions, _scratch_schema, _sql


def _times() -> tuple[datetime, datetime, datetime]:
    """(now, t1, t2): two observations 20 and 10 minutes ago, whole seconds as a record's time can be."""
    now = datetime.now(timezone.utc)
    t2 = (now - timedelta(minutes=10)).replace(microsecond=0)
    return now, t2 - timedelta(minutes=10), t2


async def _read(store, tenant: str, now: datetime) -> dict[str, dict]:
    events = await store.k8s_events(tenant, K8sEventQuery(start=now - timedelta(hours=1), end=now), now=now)
    found = {e.uid: e.model_dump() for e in events}
    assert len(found) == len(events)
    return found


def _batch(at: datetime, count: int, first: dict[str, object]) -> dict:
    """The four shapes, each seen ``at`` with ``count``, their first-time fields from ``first``."""
    resource, record = k8s_events_record("e-recv", count=count, at=at, start_time=first["recv"])
    return logs(
        (CLUSTER, [
            body_record(watched(core_event("e-watch", count=count, firstTimestamp=first["watch"])), at=at),
            body_record(pulled(core_event("e-pull", count=count, pod="checkout-2", eventTime=first["pull"])), at=at),
            body_record(watched(events_v1("e-v1", count=count, eventTime=first["v1"])), at=at),
        ]),
        (resource, [record]),
    )


async def test_an_events_first_time_is_the_one_kubernetes_reports(
    each_store, isolated_test_tenant, client: AsyncClient,  # noqa: F811
):
    """Each shape seen twice, with count 1 and then 3: once, as its newest observation, first seen when
    Kubernetes says it first happened (whole seconds, or microseconds for an ``eventTime``)."""
    now, t1, t2 = _times()
    reported = {
        "watch": t1 - timedelta(minutes=30),
        "pull": t1 - timedelta(minutes=31, microseconds=-123456),
        "v1": t1 - timedelta(minutes=32, microseconds=-654321),
        "recv": t1 - timedelta(minutes=33),
    }
    sent = {
        "watch": rfc3339(reported["watch"]), "pull": rfc3339(reported["pull"], fraction=True),
        "v1": rfc3339(reported["v1"], fraction=True), "recv": go_time(reported["recv"]),
    }
    for at, count in ((t1, 1), (t2, 3)):
        response = await client.post("/v1/logs", json=_batch(at, count, sent))
        assert response.status_code == 200, response.text

    found = await _read(each_store, isolated_test_tenant, now)
    assert sorted(found) == ["e-pull", "e-recv", "e-v1", "e-watch"]
    for shape, uid in (("watch", "e-watch"), ("pull", "e-pull"), ("v1", "e-v1"), ("recv", "e-recv")):
        event = found[uid]
        assert (event["count"], event["seen_at"]) == (3, t2), uid
        assert event.get("first_seen") == reported[shape], uid


async def test_with_no_first_time_an_event_starts_at_its_earliest_observation(
    each_store, isolated_test_tenant, client: AsyncClient,  # noqa: F811
):
    """No first-time field, Go's zero time, text that isn't a time, and a first time after the record's own:
    each event's first time is its earliest observation's time."""
    now, t1, t2 = _times()
    for at, count in ((t1, 1), (t2, 2)):
        zero, zero_record = k8s_events_record("e-zero", count=count, at=at, start_time="0001-01-01 00:00:00 +0000 UTC")
        text, text_record = k8s_events_record("e-text", count=count, at=at, start_time="yesterday")
        later = rfc3339(t2 + timedelta(minutes=5))
        response = await client.post("/v1/logs", json=logs(
            (CLUSTER, [
                body_record(watched(core_event("e-none", count=count)), at=at),
                body_record(watched(core_event("e-later", count=count, pod="checkout-3", firstTimestamp=later)), at=at),
            ]),
            (zero, [zero_record]),
            (text, [text_record]),
        ))
        assert response.status_code == 200, response.text

    found = await _read(each_store, isolated_test_tenant, now)
    assert sorted(found) == ["e-later", "e-none", "e-text", "e-zero"]
    for uid, event in found.items():
        assert (event["count"], event["seen_at"]) == (2, t2), uid
        assert event.get("first_seen") == t1, uid


async def test_first_times_round_trip_on_every_store(each_store, isolated_test_tenant):  # noqa: F811
    """Written through the store with microseconds: of an event's observations in the range, the newest is
    returned with the earliest first time, though the newest carries a later one. An observation before the
    range, with an earlier first time still, isn't read."""
    now = datetime.now(timezone.utc)
    start = now - timedelta(hours=1)
    s0, s1, s2 = start - timedelta(minutes=5), now - timedelta(minutes=20), now - timedelta(minutes=10)
    f0 = s0 - timedelta(minutes=1, microseconds=1)
    f1 = (s1 - timedelta(minutes=30)).replace(microsecond=123456)
    f2 = (s2 - timedelta(minutes=2)).replace(microsecond=654321)

    def observed(seen_at: datetime, first_seen: datetime, count: int) -> K8sEvent:
        return K8sEvent.model_validate({
            "uid": "e-1", "cluster": "prod", "namespace": "shop", "object_kind": "pod", "object_name": "checkout-1",
            "reason": "BackOff", "type": "Warning", "count": count, "seen_at": seen_at, "first_seen": first_seen,
        })

    await each_store.write_k8s_events(isolated_test_tenant, [observed(s0, f0, 1)], dedup_token="before")
    await each_store.write_k8s_events(isolated_test_tenant, [observed(s1, f1, 2), observed(s2, f2, 5)], dedup_token="in")

    [event] = await each_store.k8s_events(isolated_test_tenant, K8sEventQuery(start=start, end=now), now=now)
    dumped = event.model_dump()
    assert (dumped["count"], dumped["seen_at"]) == (5, s2)
    assert dumped.get("first_seen") == f1


async def test_the_filters_apply_to_each_observation_before_the_earliest_first_time(
    each_store, isolated_test_tenant,  # noqa: F811
):
    """An observation a reason or warnings_only filter leaves out doesn't lend the event its first time."""
    now = datetime.now(timezone.utc)
    s1, s2 = now - timedelta(minutes=20), now - timedelta(minutes=10)
    f1 = (s1 - timedelta(minutes=30)).replace(microsecond=111111)
    f2 = (s2 - timedelta(minutes=2)).replace(microsecond=222222)

    def observed(seen_at: datetime, first_seen: datetime, reason: str, type_: str, count: int) -> K8sEvent:
        return K8sEvent.model_validate({
            "uid": "e-f", "cluster": "prod", "namespace": "shop", "object_kind": "pod", "object_name": "checkout-1",
            "reason": reason, "type": type_, "count": count, "seen_at": seen_at, "first_seen": first_seen,
        })

    await each_store.write_k8s_events(isolated_test_tenant, [
        observed(s1, f1, "BackOff", "Warning", 1), observed(s2, f2, "Pulled", "Normal", 2),
    ], dedup_token="filters")

    async def read(**filters) -> tuple:
        query = K8sEventQuery(start=now - timedelta(hours=1), end=now, **filters)
        [event] = await each_store.k8s_events(isolated_test_tenant, query, now=now)
        dumped = event.model_dump()
        return dumped["seen_at"], dumped.get("first_seen")

    assert await read() == (s2, f1)
    assert await read(reasons=["Pulled"]) == (s2, f2)
    assert await read(warnings_only=True) == (s1, f1)


async def _pg_columns(conn, schema_name: str) -> set[str]:
    rows = await conn.fetch(
        "SELECT column_name FROM information_schema.columns WHERE table_schema = $1 AND table_name = 'k8s_events'",
        schema_name,
    )
    return {r["column_name"] for r in rows}


async def test_the_events_tables_keep_a_first_time(each_store, request):  # noqa: F811
    """The model, the Postgres table (from the bootstrap and from Alembic 031) and the ClickHouse table."""
    kind = request.node.callspec.params["each_store"]
    if kind == "memory":
        assert "first_seen" in K8sEvent.model_fields
    elif kind == "postgres":
        pg = request.getfixturevalue("_pg_storage")
        async with _scratch_schema(pg) as (conn, name):
            await conn.execute(_PG_SCHEMA)
            bootstrap = await _pg_columns(conn, name)
        revisions = _revisions("k8s_events")  # 031, then 032's detail codes
        async with _scratch_schema(pg) as (conn, name):
            for revision in revisions:
                for statement in _sql(revision, "upgrade"):
                    await conn.execute(statement)
            upgraded = await _pg_columns(conn, name)
        assert "first_seen_at" in bootstrap
        assert bootstrap == upgraded
    else:
        rows = (await each_store._admin.query(
            "SELECT name, type FROM system.columns WHERE database = {db:String} AND table = 'k8s_events'",
            parameters={"db": each_store._database},
        )).result_rows
        assert dict(rows).get("first_seen") == "DateTime64(6, 'UTC')"
