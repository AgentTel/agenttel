"""Process roles and ingest events across them."""

from __future__ import annotations

import socket
import uuid
from unittest.mock import AsyncMock

import pytest
from fastapi import FastAPI

from agenttel_server import main
from agenttel_server.main import mount_routes
from agenttel_server.middleware.load_shedding import INGEST_PATH_PREFIXES
from agenttel_server.models.events import AgentEvent, EventType
from agenttel_server.platform import redis_client as redis_client_module
from agenttel_server.platform.bus.base import BusMessage
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.redis_client import RedisClient, build_client
from agenttel_server.platform.roles import (
    ProcessRoles,
    RedisRequiredError,
    parse_roles,
    startup_plan,
)
from agenttel_server.platform.telemetry import ingestion as ingestion_module
from agenttel_server.platform.telemetry.ingest_events import (
    INGEST_EVENTS_TOPIC,
    IngestEvents,
    ingest_events,
)
from agenttel_server.platform.telemetry.ingestion import telemetry_ingestion

ALL = ProcessRoles(ingest=True, api=True, worker=True)


# --- parsing ----------------------------------------------------------------------------


@pytest.mark.parametrize(("value", "roles"), [
    ("all", ALL),
    ("ingest", ProcessRoles(ingest=True, api=False, worker=False)),
    ("api,worker", ProcessRoles(ingest=False, api=True, worker=True)),
    (" Worker , API ", ProcessRoles(ingest=False, api=True, worker=True)),
    ("ingest,api,worker", ALL),
    ("api,all", ALL),
])
def test_roles_parse(value, roles):
    assert parse_roles(value) == roles


@pytest.mark.parametrize("value", ["", " , ", "scheduler", "api,agents"])
def test_unknown_or_empty_roles_fail_fast(value):
    with pytest.raises(ValueError, match="AGENTTEL_ROLE"):
        parse_roles(value)


def test_labels():
    assert parse_roles("ingest,api,worker").label == "all"
    assert parse_roles("worker,api").label == "api,worker"
    assert not ALL.split and parse_roles("ingest").split


# --- startup plan -----------------------------------------------------------------------


def test_split_roles_refuse_to_start_without_redis():
    with pytest.raises(RedisRequiredError, match="REDIS_URL"):
        startup_plan(parse_roles("ingest"), redis_available=False)
    with pytest.raises(RedisRequiredError, match="AGENTTEL_ROLE=api,worker"):
        startup_plan(parse_roles("api,worker"), redis_available=False)


@pytest.mark.parametrize("roles", ["api,worker", "ingest"])
async def test_split_roles_with_redis_down_refuse_to_start_and_leave_no_client_open(monkeypatch, roles):
    built = []

    def build(url: str, **kwargs):
        client = build_client(url, **kwargs)
        client.aclose = AsyncMock(wraps=client.aclose)
        built.append(client)
        return client

    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    rc = RedisClient()
    monkeypatch.setattr(redis_client_module, "build_client", build)
    monkeypatch.setattr(main, "redis_client", rc)
    monkeypatch.setattr(main, "process_roles", parse_roles(roles))
    monkeypatch.setattr(main.settings, "redis_url", f"redis://127.0.0.1:{port}/0")

    with pytest.raises(RedisRequiredError):
        async with main.lifespan(main.app):
            pass
    assert not rc.configured
    assert [client.aclose.await_count for client in built] == [1]


def test_all_runs_everything_without_redis():
    plan = startup_plan(ALL, redis_available=False)
    assert plan.once_only and plan.control_plane and plan.run_agents and plan.background_passes
    assert plan.sketch_flush and plan.agent_events_local
    assert not plan.agent_events_from_bus  # one process: events stay local, never round-trip
    assert plan.warn_on_multiple_workers


def test_ingest_runs_only_the_sketch_flush():
    plan = startup_plan(parse_roles("ingest"), redis_available=True)
    assert plan.sketch_flush
    assert not (plan.once_only or plan.control_plane or plan.run_agents or plan.background_passes)
    assert not plan.agent_events_local and not plan.agent_events_from_bus  # it publishes on the bus
    assert not plan.warn_on_multiple_workers  # ingest scales out freely


def test_api_runs_nothing_in_the_background():
    plan = startup_plan(parse_roles("api"), redis_available=True)
    assert plan.control_plane
    assert not (plan.once_only or plan.run_agents or plan.background_passes or plan.sketch_flush)
    assert not plan.warn_on_multiple_workers


def test_the_worker_owns_once_only_work_agents_and_passes():
    plan = startup_plan(parse_roles("api,worker"), redis_available=True)
    assert plan.once_only and plan.run_agents and plan.background_passes
    assert not plan.sketch_flush
    assert plan.agent_events_local and plan.agent_events_from_bus
    assert plan.warn_on_multiple_workers


# --- routes ------------------------------------------------------------------------------


def _paths(roles: str) -> set[str]:
    app = FastAPI()
    mount_routes(app, parse_roles(roles))
    return set(app.openapi()["paths"])


def test_ingest_mounts_only_ingest_and_probes():
    paths = _paths("ingest")
    assert {"/v1/traces", "/v1/logs", "/v1/metrics", "/api/ingest/spans", "/health", "/health/ready"} <= paths
    assert not {p for p in paths if p.startswith("/api/") and not p.startswith(INGEST_PATH_PREFIXES)}


def test_api_mounts_no_ingest_routes():
    paths = _paths("api")
    assert {"/api/services", "/api/agents", "/api/data-sources/keys", "/health"} <= paths
    assert not {p for p in paths if p.startswith(INGEST_PATH_PREFIXES)}
    assert "/api/ingest/stats" in paths  # the UI's, despite the prefix


def test_worker_mounts_only_probes():
    assert _paths("worker") == {"/health", "/health/live", "/health/ready"}


def test_all_mounts_both():
    paths = _paths("all")
    assert {"/v1/traces", "/api/services", "/health"} <= paths


# --- ingest events -------------------------------------------------------------


class _FakeBus:
    def __init__(self) -> None:
        self.published: list[tuple[str, dict]] = []
        self.handlers: dict[str, object] = {}

    async def publish(self, topic, payload, sender=""):
        self.published.append((topic, payload))

    def subscribe(self, topic, handler):
        self.handlers[topic] = handler


def _event(tenant: str = "") -> AgentEvent:
    return AgentEvent(event_type=EventType.DEPLOY_DETECTED, source_agent="ingestion-pipeline",
                      data={"service": "checkout"}, tenant_id=tenant)


async def test_events_go_to_the_local_sink_when_this_process_runs_agents():
    got: list[AgentEvent] = []

    async def sink(event):
        got.append(event)

    events = IngestEvents()
    events.deliver_locally(sink)
    events.publish_to(_FakeBus())
    await events.publish(_event())
    assert [e.tenant_id for e in got] == [get_tenant_id()]  # filled from the caller's context


async def test_events_cross_processes_through_the_bus_in_their_tenant():
    bus, got = _FakeBus(), []
    ingest_side, worker_side = IngestEvents(), IngestEvents()
    ingest_side.publish_to(bus)

    async def sink(event):
        got.append((event, get_tenant_id()))

    worker_side.forward_from(bus, sink)
    await ingest_side.publish(_event("tenant-a"))

    [(topic, payload)] = bus.published
    assert topic == INGEST_EVENTS_TOPIC
    caller = get_tenant_id()
    await bus.handlers[INGEST_EVENTS_TOPIC](BusMessage(from_agent="x", to_agent="*", topic=topic, payload=payload))
    [(event, tenant_during_delivery)] = got
    assert (event.event_type, event.data, event.tenant_id) == (EventType.DEPLOY_DETECTED, {"service": "checkout"},
                                                               "tenant-a")
    assert tenant_during_delivery == "tenant-a" and get_tenant_id() == caller


async def test_malformed_bus_events_are_skipped():
    bus, got = _FakeBus(), []
    events = IngestEvents()

    async def sink(event):
        got.append(event)

    events.forward_from(bus, sink)
    for payload in ({"event_type": "no.such.type", "tenant_id": "t"}, {"event_type": "deploy.detected"}):
        await bus.handlers[INGEST_EVENTS_TOPIC](BusMessage(from_agent="x", to_agent="*", topic="", payload=payload))
    assert got == []


async def test_a_failing_sink_never_fails_ingest():
    async def broken(event):
        raise RuntimeError("agent crashed")

    events = IngestEvents()
    events.deliver_locally(broken)
    await events.publish(_event())  # logged, not raised


async def test_span_anomalies_raise_one_event_per_operation_a_minute(monkeypatch):
    got: list[AgentEvent] = []

    async def sink(event):
        got.append(event)

    monkeypatch.setattr(ingest_events, "_sink", sink)
    service = f"svc-{uuid.uuid4().hex[:8]}"
    anomalous = {"agenttel.anomaly.detected": True, "agenttel.anomaly.score": 0.9}

    def span(operation):
        return {"service_name": service, "operation_name": operation, "duration_ms": 5, "attributes": anomalous}

    await telemetry_ingestion.ingest([span("GET /a"), span("GET /a"), span("GET /b")])
    await telemetry_ingestion.ingest([span("GET /a")])
    assert sorted(e.data["operation"] for e in got) == ["GET /a", "GET /b"]
    assert got[0].event_type == EventType.ANOMALY_DETECTED and got[0].data["score"] == 0.9

    monkeypatch.setattr(ingestion_module, "ANOMALY_EVENT_INTERVAL_SEC", 0.0)
    await telemetry_ingestion.ingest([span("GET /a")])
    assert len(got) == 3


async def test_events_older_than_five_minutes_are_not_replayed():
    from datetime import datetime, timedelta, timezone

    bus, got = _FakeBus(), []
    events = IngestEvents()

    async def sink(event):
        got.append(event)

    events.forward_from(bus, sink)
    old = _event("tenant-a")
    old.timestamp = datetime.now(timezone.utc) - timedelta(minutes=30)
    for event in (old, _event("tenant-a")):
        payload = {"event_type": event.event_type.value, "source_agent": "x", "data": {},
                   "timestamp": event.timestamp.isoformat(), "tenant_id": "tenant-a"}
        await bus.handlers[INGEST_EVENTS_TOPIC](BusMessage(from_agent="x", to_agent="*", topic="", payload=payload))
    assert len(got) == 1
