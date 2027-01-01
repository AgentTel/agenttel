"""Deploys reach the agents.

    POST /api/deployments ───────────── source "api"      ┐
    a span's new service.version ────── source "detected" ├─▶ deployments ─▶ deploy.detected ─▶ agents
    an AgentTel deploy log, new version ─ source "log"     ┘
    GET /api/deployments ─▶ newest first, from/to, per tenant
"""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from ulid import ULID

from agenttel_server.agents.coordinator import coordinator
from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.api import deployments as deployments_api
from agenttel_server.auth.models import Role
from agenttel_server.data.storage import storage
from agenttel_server.middleware import ingest_auth
from agenttel_server.models.deployment import Deployment, DeploymentSource
from agenttel_server.models.events import AgentEvent, EventType
from agenttel_server.models.slo import SloType
from agenttel_server.platform import deployments
from agenttel_server.platform.deployments import BASELINE_WINDOW, DeployTracker, deploy_tracker
from agenttel_server.platform.ingest_keys import new_ingest_key
from agenttel_server.platform.telemetry.ingestion import telemetry_ingestion
from agenttel_server.platform.time_range import parse_time
from tests.sli_traffic import OPERATION, SERVICE, save_slo, seed_operation, write_traffic


def _ago(**delta) -> datetime:
    return datetime.now(timezone.utc) - timedelta(**delta)


def _iso(at: datetime) -> str:
    return at.isoformat().replace("+00:00", "Z")


async def _post(client, service: str = SERVICE, version: str = "1.0", **body):
    return await client.post("/api/deployments", json={"service": service, "version": version, **body})


async def _list(**window) -> list[Deployment]:
    return await storage.list_deployments(start=_ago(days=1), end=_ago(minutes=-10), **window)


def _span(version: str | None, at: datetime, service: str = SERVICE, **resource) -> dict:
    if version is not None:
        resource["service.version"] = version
    return {
        "service_name": service,
        "operation_name": OPERATION,
        "start_time": at.isoformat(),
        "end_time": (at + timedelta(milliseconds=40)).isoformat(),
        "resource_attributes": resource,
    }


class _Clock:
    """The deploy tracker's clock (the baseline window's), moved by the test."""

    def __init__(self) -> None:
        self.now = 1_000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, by: timedelta = BASELINE_WINDOW) -> None:
        """By default, past the window a service with no deploy recorded starts with."""
        self.now += by.total_seconds()


@pytest.fixture
def clock(monkeypatch) -> _Clock:
    tracker_clock = _Clock()
    monkeypatch.setattr(deployments, "_monotonic", tracker_clock)
    return tracker_clock


@pytest.fixture
def deploy_events():
    """The deploy.detected events published during the test."""
    seen: list[AgentEvent] = []
    subscriber = f"test-deploys-{uuid.uuid4().hex[:8]}"

    async def handler(event: AgentEvent) -> None:
        seen.append(event)

    coordinator.subscribe(subscriber, EventType.DEPLOY_DETECTED, handler)
    yield seen
    coordinator.unsubscribe(subscriber, EventType.DEPLOY_DETECTED)


# ── POST and GET ─────────────────────────────────────────────────────────────


async def test_a_posted_deploy_is_listed_with_the_version_it_replaced(client, deploy_events):
    first = await _post(client, version="1.0", deployed_at=_iso(_ago(hours=2)))
    second = await _post(client, version="1.1", environment="production", deployed_at=_iso(_ago(hours=1)))

    assert first.status_code == second.status_code == 201
    created = second.json()["data"]
    assert set(created) == {"id", "service", "version", "previous_version", "environment", "deployed_at", "source"}
    assert (created["service"], created["version"], created["previous_version"]) == (SERVICE, "1.1", "1.0")
    assert (created["environment"], created["source"]) == ("production", "api")
    assert first.json()["data"]["previous_version"] is None
    assert str(ULID.from_str(created["id"])) == created["id"]

    listed = (await client.get("/api/deployments")).json()["data"]
    assert [d["version"] for d in listed] == ["1.1", "1.0"]  # newest first
    assert listed[0] == created

    # Every recorded deploy tells the agents, as the Error Budget agent reads it.
    [_, event] = deploy_events
    assert (event.data["service"], event.data["version"], event.data["previous_version"]) == (SERVICE, "1.1", "1.0")
    assert datetime.fromisoformat(event.data["timestamp"]) == datetime.fromisoformat(created["deployed_at"])
    assert event.data["source"] == "api"


async def test_deployed_at_defaults_to_now(client):
    before = datetime.now(timezone.utc)
    created = (await _post(client)).json()["data"]
    assert before <= datetime.fromisoformat(created["deployed_at"]) <= datetime.now(timezone.utc)


async def test_previous_version_is_the_last_one_recorded_before_the_deploy(client):
    await _post(client, version="1.0", deployed_at=_iso(_ago(hours=3)))
    await _post(client, version="3.0", deployed_at=_iso(_ago(hours=1)))

    backfilled = (await _post(client, version="2.0", deployed_at=_iso(_ago(hours=2)))).json()["data"]
    other = (await _post(client, service="search", version="9.0")).json()["data"]

    assert backfilled["previous_version"] == "1.0"
    assert other["previous_version"] is None  # another service's history doesn't count


async def test_from_to_service_and_limit_filter_the_list(client):
    for version, hours in (("1.0", 72), ("1.1", 5), ("1.2", 1)):
        await _post(client, version=version, deployed_at=_iso(_ago(hours=hours)))
    await _post(client, service="search", version="7.0", deployed_at=_iso(_ago(hours=2)))

    async def versions(**params) -> list[str]:
        response = await client.get("/api/deployments", params=params)
        assert response.status_code == 200, response.text
        return [d["version"] for d in response.json()["data"]]

    assert await versions(service=SERVICE) == ["1.2", "1.1", "1.0"]
    assert await versions(service=SERVICE, **{"from": "now-6h"}) == ["1.2", "1.1"]
    assert await versions(service=SERVICE, **{"from": "now-1d", "to": "now-3h"}) == ["1.1"]
    assert await versions(**{"from": _iso(_ago(hours=3)), "to": "now"}) == ["1.2", "7.0"]
    assert await versions(**{"to": "now-2d"}) == ["1.0"]  # from defaults to 7 days before to
    assert await versions(limit=2) == ["1.2", "7.0"]
    assert await versions(service="nothing-here") == []


async def test_the_default_list_is_the_last_7_days(client):
    await _post(client, version="old", deployed_at=_iso(_ago(days=8)))
    await _post(client, version="new", deployed_at=_iso(_ago(days=6)))

    listed = (await client.get("/api/deployments")).json()["data"]

    assert [d["version"] for d in listed] == ["new"]


async def test_deploys_are_per_tenant(client):
    await _post(client, version="mine")
    other_tenant = {"X-Test-Tenant": f"test_{uuid.uuid4().hex[:8]}"}

    assert (await client.get("/api/deployments", headers=other_tenant)).json()["data"] == []
    theirs = (await client.post(
        "/api/deployments", json={"service": SERVICE, "version": "theirs"}, headers=other_tenant,
    )).json()["data"]
    assert theirs["previous_version"] is None  # tenant A's deploy isn't their history
    assert [d["version"] for d in (await client.get("/api/deployments")).json()["data"]] == ["mine"]


@pytest.mark.parametrize("body", [
    {"version": "1.0"},
    {"service": SERVICE},
    {"service": "  ", "version": "1.0"},
    {"service": SERVICE, "version": ""},
    {"service": SERVICE, "version": "1.0", "deployed_at": "yesterday"},
    {"service": SERVICE, "version": "1.0", "deployed_at": "2026-10-27T10:00:00"},  # no timezone
])
async def test_a_deploy_needs_a_service_a_version_and_a_real_time(client, body):
    response = await client.post("/api/deployments", json=body)
    assert response.status_code == 422
    assert await _list() == []


async def test_a_deploy_may_be_stamped_at_most_5_minutes_ahead(client):
    too_far = await _post(client, version="later", deployed_at=_iso(_ago(minutes=-10)))
    skewed = await _post(client, version="skewed", deployed_at=_iso(_ago(minutes=-3)))

    assert too_far.status_code == 422
    assert "5 minutes" in too_far.json()["detail"]
    assert skewed.status_code == 201
    # The default list reaches that far ahead, so a fast clock doesn't hide a deploy.
    assert [d["version"] for d in (await client.get("/api/deployments")).json()["data"]] == ["skewed"]


@pytest.mark.parametrize("params", [
    {"from": "last tuesday"},
    {"from": "now-1h", "to": "now-2h"},
    {"from": "now-91d"},
    {"limit": 0},
    {"limit": 501},
])
async def test_a_list_refuses_ranges_it_cant_answer(client, params):
    assert (await client.get("/api/deployments", params=params)).status_code == 422


async def test_a_list_reaches_back_the_full_90_days(client):
    """The default end, 5 minutes ahead for a fast pipeline clock, doesn't shorten it."""
    await _post(client, version="old", deployed_at=_iso(_ago(days=89)))

    response = await client.get("/api/deployments", params={"from": "now-90d"})

    assert response.status_code == 200, response.text
    assert [d["version"] for d in response.json()["data"]] == ["old"]
    assert (await client.get("/api/deployments", params={"from": "now-91d"})).status_code == 422


def test_times_are_iso_8601_or_relative_to_now():
    """The list's from/to read like every time range (platform/time_range.py)."""
    now = datetime(2026, 10, 27, 12, 0, tzinfo=timezone.utc)
    assert parse_time("now", now) == now
    assert parse_time("now-15m", now) == now - timedelta(minutes=15)
    assert parse_time("now-6h", now) == now - timedelta(hours=6)
    assert parse_time("now-7d", now) == now - timedelta(days=7)
    assert parse_time("2026-10-27T08:00:00Z", now) == now - timedelta(hours=4)
    assert parse_time("2026-10-27T10:00:00+02:00", now) == now - timedelta(hours=4)
    assert parse_time("2026-10-27T08:00:00", now) == now - timedelta(hours=4)  # naive is UTC


async def test_operators_and_ingest_keys_record_deploys_viewers_dont(client, as_role, isolated_test_tenant):
    viewer, operator = await as_role(Role.VIEWER), await as_role(Role.OPERATOR)
    raw_key, key_hash = new_ingest_key()
    await storage.save_ingest_key(
        key_id=str(ULID()), name="ci", key_hash=key_hash, key_prefix=raw_key[:12], client_name="ci",
        environment="production", rate_limit_rpm=0, created_at=datetime.now(timezone.utc).isoformat(),
        tenant_id=isolated_test_tenant,
    )
    body = {"service": SERVICE, "version": "1.0"}

    assert (await client.post("/api/deployments", json=body)).status_code == 401
    assert (await client.post("/api/deployments", json=body, headers={"X-AgentTel-API-Key": "at_wrong"})).status_code == 401
    assert (await client.post("/api/deployments", json=body, headers=viewer)).status_code == 403
    assert (await client.post("/api/deployments", json=body, headers=operator)).status_code == 201
    from_ci = await client.post("/api/deployments", json={**body, "version": "1.1"}, headers={"X-AgentTel-API-Key": raw_key})
    assert from_ci.status_code == 201
    assert from_ci.json()["data"]["previous_version"] == "1.0"  # the key's tenant

    assert (await client.get("/api/deployments")).status_code == 401
    listed = await client.get("/api/deployments", headers=viewer)
    assert [d["version"] for d in listed.json()["data"]] == ["1.1", "1.0"]


async def test_a_pipelines_ingest_key_is_noted_used_and_works_until_revoked(client, as_role):
    """Posting a deploy uses the key like ingest does: last_used_at, the rotation grace,
    revocation. A deploy isn't a span, so a first-app key's kept copy stays."""
    await as_role(Role.OPERATOR)  # auth on
    raw_key, key_hash = new_ingest_key()
    key_id, now = str(ULID()), datetime.now(timezone.utc)
    assert await storage.add_ingest_key_once(
        key_id=key_id, name="first-app", key_hash=key_hash, key_prefix=raw_key[:12], client_name="ci",
        environment="production", rate_limit_rpm=0, created_at=now,
        reveal_ciphertext="kept-copy", reveal_until=now + timedelta(hours=24),
    )
    ci = {"X-AgentTel-API-Key": raw_key}

    async def post(version: str) -> int:
        ingest_auth.ingest_key_cache.clear()  # read the key's row as it is now
        response = await client.post("/api/deployments", json={"service": SERVICE, "version": version}, headers=ci)
        return response.status_code

    assert await post("1.0") == 201
    [key] = [k for k in await storage.list_ingest_keys() if k["id"] == key_id]
    assert key["last_used_at"] is not None
    assert await storage.get_ingest_key_reveal(key_id) is not None

    await storage.deprecate_ingest_key(key_id, grace_hours=24)  # rotated: works through the grace
    assert await post("1.1") == 201
    await storage.revoke_ingest_key(key_id)
    assert await post("1.2") == 401
    assert [d.version for d in await _list()] == ["1.1", "1.0"]


def test_the_stub_is_gone():
    assert "not yet implemented" not in Path(deployments_api.__file__).read_text().lower()


# ── Detected from service.version ───────────────────────────────────────────


async def test_a_new_service_version_is_one_deploy(deploy_events, clock):
    await telemetry_ingestion.ingest([_span("1.0", _ago(minutes=20))])
    assert await _list() == []  # a service's first version is not a deploy

    clock.advance()
    at = _ago(minutes=10)
    await telemetry_ingestion.ingest([
        _span("1.1", at + timedelta(seconds=5), **{"deployment.environment.name": "production"}),
        _span("1.1", at, **{"deployment.environment.name": "production"}),
    ])
    await telemetry_ingestion.ingest([_span("1.1", _ago(minutes=5)) for _ in range(3)])

    [deploy] = await _list()
    assert (deploy.version, deploy.previous_version, deploy.source) == ("1.1", "1.0", DeploymentSource.DETECTED)
    assert deploy.deployed_at == at  # its first span
    assert deploy.environment == "production"
    [event] = deploy_events
    assert (event.data["service"], event.data["version"], event.data["source"]) == (SERVICE, "1.1", "detected")


async def test_a_new_services_first_version_adds_nothing():
    await telemetry_ingestion.ingest([_span("1.0", _ago(minutes=10))])
    await telemetry_ingestion.ingest([_span("5.0", _ago(minutes=5), service="brand-new")])

    assert await _list() == []


async def test_a_restart_does_not_record_the_deploy_again(clock):
    await telemetry_ingestion.ingest([_span("1.0", _ago(minutes=20))])
    clock.advance()
    await telemetry_ingestion.ingest([_span("1.1", _ago(minutes=15))])

    deploy_tracker.forget()  # a restart: the cache is empty, the table isn't
    await telemetry_ingestion.ingest([_span("1.1", _ago(minutes=10))])
    assert [d.version for d in await _list()] == ["1.1"]

    await telemetry_ingestion.ingest([_span("1.2", _ago(minutes=5))])
    assert [(d.version, d.previous_version) for d in await _list()] == [("1.2", "1.1"), ("1.1", "1.0")]


async def test_a_rolling_deploy_is_one_deploy(clock):
    """Old and new replicas both serve until the rollout ends: spans alternate versions."""
    await telemetry_ingestion.ingest([_span("1.0", _ago(minutes=20))])
    clock.advance()
    start = _ago(minutes=10)
    await telemetry_ingestion.ingest([
        _span(version, start + timedelta(seconds=i)) for i, version in enumerate(["1.1", "1.0", "1.1", "1.0", "1.1"])
    ])
    await telemetry_ingestion.ingest([_span("1.0", _ago(minutes=5)), _span("1.1", _ago(minutes=4))])

    [deploy] = await _list()
    assert (deploy.version, deploy.previous_version, deploy.deployed_at) == ("1.1", "1.0", start)


async def test_the_older_environment_attribute_is_read_too(clock):
    await telemetry_ingestion.ingest([_span("1.0", _ago(minutes=10))])
    clock.advance()
    await telemetry_ingestion.ingest([_span("1.1", _ago(minutes=5), **{"deployment.environment": "staging"})])

    [deploy] = await _list()
    assert deploy.environment == "staging"


async def test_spans_without_a_version_are_not_deploys():
    await telemetry_ingestion.ingest([_span(None, _ago(minutes=10)), _span(None, _ago(minutes=5))])
    assert await _list() == []


async def test_a_version_a_pipeline_posted_is_not_detected_again(client, clock):
    """In split roles the API process records it; ingest's cache hasn't heard."""
    await telemetry_ingestion.ingest([_span("1.0", _ago(minutes=20))])
    clock.advance()
    await storage.record_deployment(Deployment(
        id=str(ULID()), service=SERVICE, version="1.1", deployed_at=_ago(minutes=15), source=DeploymentSource.API,
    ))
    await telemetry_ingestion.ingest([_span("1.1", _ago(minutes=14))])

    [deploy] = await _list()
    assert deploy.source == DeploymentSource.API


async def test_two_ingest_processes_record_a_change_once():
    first, second = DeployTracker(), DeployTracker()
    await storage.record_deployment(Deployment(
        id=str(ULID()), service=SERVICE, version="1.0", deployed_at=_ago(hours=1), source=DeploymentSource.API,
    ))
    for tracker in (first, second):
        await tracker.observe(SERVICE, "1.0", at=_ago(minutes=30), environment=None, source=DeploymentSource.DETECTED)

    recorded = [
        await tracker.observe(SERVICE, "1.1", at=_ago(minutes=5), environment=None, source=DeploymentSource.DETECTED)
        for tracker in (first, second)
    ]

    assert [d is not None for d in recorded] == [True, False]
    assert [d.version for d in await _list()] == ["1.1", "1.0"]


async def _observe(tracker: DeployTracker, version: str, minutes_ago: int) -> Deployment | None:
    return await tracker.observe(
        SERVICE, version, at=_ago(minutes=minutes_ago), environment=None, source=DeploymentSource.DETECTED,
    )


async def test_two_cold_processes_seeing_a_rollout_in_opposite_orders_record_no_rollback(clock):
    """Mid-rollout, with no deploy recorded: one process starts on the old replicas'
    spans, the other on the new ones'. The version a recorded deploy replaced is
    not new to the second process, so it records no reverse "rollback"."""
    old_first, new_first = DeployTracker(), DeployTracker()
    await _observe(old_first, "1.0", 30)
    clock.advance()
    await _observe(new_first, "2.0", 20)  # still no deploy recorded: 2.0 is where it starts
    await _observe(old_first, "2.0", 20)
    clock.advance()
    await _observe(new_first, "1.0", 10)
    await _observe(old_first, "1.0", 5)
    await _observe(new_first, "2.0", 5)

    recorded = [(d.version, d.previous_version) for d in await _list()]
    assert len(recorded) <= 1
    assert ("1.0", "2.0") not in recorded


async def test_versions_seen_in_the_first_window_are_where_a_service_starts(clock):
    """A canary's spans may come first: the stable version after it is no rollback."""
    await telemetry_ingestion.ingest([_span("2.0-canary", _ago(minutes=10))])
    clock.advance(BASELINE_WINDOW / 2)
    await telemetry_ingestion.ingest([_span("1.0", _ago(minutes=9)), _span("2.0-canary", _ago(minutes=8))])
    clock.advance(BASELINE_WINDOW / 2)  # the window is over: both versions are known
    await telemetry_ingestion.ingest([_span("1.0", _ago(minutes=7)), _span("2.0-canary", _ago(minutes=6))])

    assert await _list() == []


async def test_a_new_version_after_the_first_window_is_a_deploy(clock, deploy_events):
    await telemetry_ingestion.ingest([_span("1.0", _ago(minutes=20))])
    clock.advance()
    await telemetry_ingestion.ingest([_span("1.1", _ago(minutes=5))])

    [deploy] = await _list()
    assert (deploy.version, deploy.previous_version) == ("1.1", "1.0")
    assert [e.data["version"] for e in deploy_events] == ["1.1"]


# ── Posted and detected: one deploy ─────────────────────────────────────────


async def test_a_post_after_ingest_noticed_the_version_takes_that_deploy_over(client, clock, deploy_events):
    await telemetry_ingestion.ingest([_span("1.0", _ago(minutes=40))])
    clock.advance()
    at = _ago(minutes=20)
    await telemetry_ingestion.ingest([_span("1.1", at)])
    [noticed] = await _list()

    response = await _post(client, version="1.1", environment="production")  # after the rollout

    assert response.status_code == 201
    posted = response.json()["data"]
    assert (posted["id"], posted["source"], posted["previous_version"]) == (noticed.id, "api", "1.0")
    assert datetime.fromisoformat(posted["deployed_at"]) == at  # when 1.1 started serving
    assert posted["environment"] == "production"  # the post fills what ingest didn't know
    assert [d.model_dump(mode="json") for d in await _list()] == [posted]
    assert [e.data["source"] for e in deploy_events] == ["detected"]  # the agents heard once


async def test_a_post_stamped_before_ingest_noticed_the_version_is_that_deploy(client, deploy_events):
    """The pipeline stamps when its rollout began, a little before the new version's first span."""
    await _post(client, version="1.0", deployed_at=_iso(_ago(hours=1)))
    noticed = await storage.record_new_version_deployment(Deployment(
        id=str(ULID()), service=SERVICE, version="1.1", previous_version="1.0",
        deployed_at=_ago(minutes=20), source=DeploymentSource.DETECTED,
    ))
    started = _ago(minutes=25)

    posted = (await _post(client, version="1.1", deployed_at=_iso(started))).json()["data"]

    assert (posted["id"], posted["source"]) == (noticed.id, "api")
    assert datetime.fromisoformat(posted["deployed_at"]) == started
    assert [d.version for d in await _list()] == ["1.1", "1.0"]
    assert [e.data["version"] for e in deploy_events] == ["1.0"]


async def test_a_posted_rollback_to_a_version_ingest_noticed_is_a_deploy_of_its_own(client, clock, deploy_events):
    """Ingest noticed 0.9 -> 1.0 five hours ago and 1.0 -> 1.1 two hours ago; the pipeline
    posts the rollback to 1.0. The 1.0 ingest noticed isn't what ran before the post (1.1
    came between), so the post is a new deploy, the agents hear of it, and 1.0 runs now."""
    await telemetry_ingestion.ingest([_span("0.9", _ago(hours=6))])
    clock.advance()
    await telemetry_ingestion.ingest([_span("1.0", _ago(hours=5))])
    await telemetry_ingestion.ingest([_span("1.1", _ago(hours=2))])

    response = await _post(client, version="1.0")  # after the rollback
    await telemetry_ingestion.ingest([_span("1.0", _ago())])
    await telemetry_ingestion.ingest([_span("1.2", _ago())])

    assert response.status_code == 201
    rollback = response.json()["data"]
    assert (rollback["version"], rollback["previous_version"], rollback["source"]) == ("1.0", "1.1", "api")
    assert [(d.version, d.previous_version, d.source.value) for d in await _list()] == [
        ("1.2", "1.0", "detected"),  # replaced the rolled-back version
        ("1.0", "1.1", "api"),
        ("1.1", "1.0", "detected"),
        ("1.0", "0.9", "detected"),
    ]
    assert [(e.data["version"], e.data["source"]) for e in deploy_events] == [
        ("1.0", "detected"), ("1.1", "detected"), ("1.0", "api"), ("1.2", "detected"),
    ]


async def test_a_post_stamped_before_another_versions_deploy_is_not_the_one_noticed_after(client, deploy_events):
    """A pipeline backfilling: 1.1 five hours ago, 2.0 four hours ago. The 1.1 ingest noticed
    three hours ago (a rollback) came after 2.0, so it's not the deploy posted before it."""
    noticed = await storage.record_new_version_deployment(Deployment(
        id=str(ULID()), service=SERVICE, version="1.1", previous_version="2.0",
        deployed_at=_ago(hours=3), source=DeploymentSource.DETECTED,
    ))
    await _post(client, version="2.0", deployed_at=_iso(_ago(hours=4)))

    posted = (await _post(client, version="1.1", deployed_at=_iso(_ago(hours=5)))).json()["data"]

    assert posted["id"] != noticed.id
    assert [(d.version, d.source.value) for d in await _list()] == [
        ("1.1", "detected"), ("2.0", "api"), ("1.1", "api"),
    ]
    assert [e.data["version"] for e in deploy_events] == ["2.0", "1.1"]


async def test_a_post_before_ingest_notices_the_version_is_the_only_deploy(client, clock, deploy_events):
    """Another ingest process (split roles) hasn't heard of the post: the table settles it."""
    other_process = DeployTracker()
    await _observe(other_process, "1.0", 40)
    clock.advance()

    assert (await _post(client, version="1.1", deployed_at=_iso(_ago(minutes=20)))).status_code == 201
    assert await _observe(other_process, "1.1", 19) is None

    [deploy] = await _list()
    assert (deploy.version, deploy.source) == ("1.1", DeploymentSource.API)
    assert [e.data["source"] for e in deploy_events] == ["api"]


async def test_a_backfilled_post_does_not_move_the_service_back(client, clock):
    """A pipeline reporting an old deploy: the next detected deploy replaced what runs now."""
    await telemetry_ingestion.ingest([_span("1.0", _ago(minutes=40))])
    clock.advance()
    await telemetry_ingestion.ingest([_span("3.0", _ago(minutes=30))])

    backfilled = await _post(client, version="2.0", deployed_at=_iso(_ago(days=2)))
    await telemetry_ingestion.ingest([_span("4.0", _ago(minutes=10))])

    assert backfilled.status_code == 201
    deploys = await storage.list_deployments(start=_ago(days=3), end=_ago(minutes=-10))
    assert [(d.version, d.previous_version) for d in deploys] == [("4.0", "3.0"), ("3.0", "1.0"), ("2.0", None)]


async def test_a_post_a_day_after_ingest_noticed_the_version_is_another_deploy(client, deploy_events):
    await storage.record_new_version_deployment(Deployment(
        id=str(ULID()), service=SERVICE, version="1.1", previous_version="1.0", environment="production",
        deployed_at=_ago(days=2), source=DeploymentSource.DETECTED,
    ))

    posted = (await _post(client, version="1.1")).json()["data"]

    assert [(d.version, d.source) for d in await storage.list_deployments(
        start=_ago(days=3), end=_ago(minutes=-10),
    )] == [("1.1", DeploymentSource.API), ("1.1", DeploymentSource.DETECTED)]
    assert [e.data["deployment_id"] for e in deploy_events] == [posted["id"]]


# ── Detected from AgentTel deploy logs ──────────────────────────────────────


def _deploy_log(body: str, service: str = SERVICE, event_name: str | None = "agenttel.deployment.info", **resource) -> dict:
    record: dict = {"severityText": "INFO", "body": {"stringValue": body}}
    if event_name:
        record["attributes"] = [{"key": "event.name", "value": {"stringValue": event_name}}]
    attributes = [{"key": "service.name", "value": {"stringValue": service}}]
    attributes += [{"key": k, "value": {"stringValue": v}} for k, v in resource.items()]
    return {"resourceLogs": [{"resource": {"attributes": attributes}, "scopeLogs": [{"logRecords": [record]}]}]}


async def test_the_sdks_deploy_log_records_a_new_version(client, deploy_events, clock):
    """agenttel.deployment.info, sent at every start: a deploy only when the version is new."""
    for version in ("2.0", "2.0", "2.1", "2.1"):  # a start, a restart, a deploy, another replica
        if version == "2.1":
            clock.advance()
        body = f'{{"version": "{version}", "commit_sha": "abc", "timestamp": "{_iso(_ago(minutes=1))}"}}'
        assert (await client.post("/v1/logs", json=_deploy_log(body))).status_code == 200

    [deploy] = await _list()
    assert (deploy.version, deploy.previous_version, deploy.source) == ("2.1", "2.0", DeploymentSource.LOG)
    assert [e.data["version"] for e in deploy_events] == ["2.1"]


async def test_a_deploy_log_without_a_version_falls_back_to_the_resource(client, clock):
    await client.post("/v1/logs", json=_deploy_log("{}", **{"service.version": "3.0"}))
    clock.advance()
    await client.post("/v1/logs", json=_deploy_log(
        "agenttel.deploy finished", event_name=None,
        **{"service.version": "3.1", "deployment.environment.name": "production"},
    ))

    [deploy] = await _list()
    assert (deploy.version, deploy.previous_version, deploy.environment) == ("3.1", "3.0", "production")


async def test_a_deploy_log_reads_the_registry_and_otel_names(client, clock, caplog):
    await client.post("/v1/logs", json=_deploy_log('{"version": "3.9"}'))  # the first version is the baseline
    clock.advance()
    body = '{"agenttel.deployment.version": "4.0", "deployment.environment": "production"}'
    with caplog.at_level(logging.DEBUG, logger="agenttel_server.models.telemetry"):
        await client.post("/v1/logs", json=_deploy_log(body))

    [deploy] = await _list()
    assert (deploy.version, deploy.environment) == ("4.0", "production")
    assert [r for r in caplog.records if r.name == "agenttel_server.models.telemetry"] == []


async def test_a_deploy_log_still_takes_the_old_names_and_logs_them(client, clock, caplog):
    await client.post("/v1/logs", json=_deploy_log('{"version": "3.9"}'))  # the first version is the baseline
    clock.advance()
    body = '{"agenttel.deploy.version": "4.0", "agenttel.deploy.environment": "staging"}'
    with caplog.at_level(logging.DEBUG, logger="agenttel_server.models.telemetry"):
        await client.post("/v1/logs", json=_deploy_log(body))

    [deploy] = await _list()
    assert (deploy.version, deploy.environment) == ("4.0", "staging")
    assert "agenttel.deploy.version" in caplog.text
    assert "agenttel.deploy.environment" in caplog.text


async def test_a_deploy_log_whose_version_is_unknown_names_none(client, clock):
    """"unknown" is what a sender writes without a version: the resource's counts, or none does."""
    await client.post("/v1/logs", json=_deploy_log('{"version": "unknown"}', **{"service.version": "3.0"}))
    clock.advance()
    await client.post("/v1/logs", json=_deploy_log('{"version": "unknown"}', **{"service.version": "3.1"}))
    await client.post("/v1/logs", json=_deploy_log('{"version": "Unknown"}'))
    await client.post("/v1/logs", json=_deploy_log('{"version": ""}'))

    [deploy] = await _list()
    assert (deploy.version, deploy.previous_version) == ("3.1", "3.0")


async def test_a_deploy_log_with_a_kvlist_body_is_recorded(client, clock):
    """A kvlist body was stored as "", so the version it named was never seen."""
    await client.post("/v1/logs", json=_deploy_log('{"version": "3.9"}'))  # the first version is the baseline
    clock.advance()
    payload = _deploy_log("")
    payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]["body"] = {"kvlistValue": {"values": [
        {"key": "version", "value": {"stringValue": "4.0"}},
        {"key": "deployment.environment", "value": {"stringValue": "production"}},
        {"key": "commit", "value": {"kvlistValue": {"values": [{"key": "sha", "value": {"stringValue": "abc"}}]}}},
    ]}}
    assert (await client.post("/v1/logs", json=payload)).status_code == 200

    [deploy] = await _list()
    assert (deploy.version, deploy.previous_version, deploy.environment) == ("4.0", "3.9", "production")


async def test_a_list_or_map_names_no_deploy_version_or_environment(client, clock):
    """Structured attributes now reach the deploy check: they name nothing, the body still does."""
    await client.post("/v1/logs", json=_deploy_log('{"version": "3.9"}'))
    clock.advance()
    payload = _deploy_log('{"version": "4.0", "environment": "staging"}')
    payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]["attributes"] += [
        {"key": "agenttel.deployment.version", "value": {"arrayValue": {"values": [{"stringValue": "9.9"}]}}},
        {"key": "deployment.environment", "value": {"kvlistValue": {"values": [
            {"key": "name", "value": {"stringValue": "production"}},
        ]}}},
    ]
    assert (await client.post("/v1/logs", json=payload)).status_code == 200

    [deploy] = await _list()
    assert (deploy.version, deploy.environment) == ("4.0", "staging")


@pytest.mark.parametrize("value", [
    pytest.param({"arrayValue": {"values": [{"stringValue": "9.9"}]}}, id="array"),
    pytest.param({"kvlistValue": {"values": [{"key": "v", "value": {"stringValue": "9.9"}}]}}, id="kvlist"),
    pytest.param({"bytesValue": "OS45"}, id="bytes"),
])
async def test_a_structured_or_bytes_resource_value_names_no_deploy_version_or_environment(client, clock, value):
    """The resource is kept as text, but its JSON or base64 text is no version or environment."""
    await client.post("/v1/logs", json=_deploy_log('{"version": "3.9"}'))
    clock.advance()
    payload = _deploy_log("{}")
    payload["resourceLogs"][0]["resource"]["attributes"].append({"key": "service.version", "value": value})
    assert (await client.post("/v1/logs", json=payload)).status_code == 200
    assert await _list() == []

    payload = _deploy_log('{"version": "4.0"}')
    payload["resourceLogs"][0]["resource"]["attributes"].append({"key": "deployment.environment", "value": value})
    assert (await client.post("/v1/logs", json=payload)).status_code == 200

    [deploy] = await _list()
    assert (deploy.version, deploy.environment) == ("4.0", None)


async def test_a_structured_body_that_mentions_the_marker_is_no_deploy_log(client, clock, deploy_events):
    """Only event.name or a string body marks a deploy log, not text inside a map's JSON."""
    await client.post("/v1/logs", json=_deploy_log('{"version": "3.9"}'))
    clock.advance()
    payload = _deploy_log("", event_name=None, **{"service.version": "4.1"})
    payload["resourceLogs"][0]["scopeLogs"][0]["logRecords"][0]["body"] = {"kvlistValue": {"values": [
        {"key": "note", "value": {"stringValue": "set agenttel.deployment.version in the chart"}},
        {"key": "version", "value": {"stringValue": "4.0"}},
    ]}}
    assert (await client.post("/v1/logs", json=payload)).status_code == 200

    assert await _list() == []
    assert deploy_events == []


async def test_a_log_that_mentions_a_deploy_is_not_one(client, deploy_events):
    await client.post("/v1/logs", json=_deploy_log("deploy freeze checked", event_name=None))
    await client.post("/v1/logs", json=_deploy_log("deployed the cache", event_name=None, **{"service.version": "1"}))

    assert await _list() == []
    assert deploy_events == []


# ── The Error Budget agent correlates every source ──────────────────────────


async def _burn_after_30_minutes_ago(store) -> None:
    """Clean traffic until 30 minutes ago, 2 % errors after."""
    await seed_operation()
    await save_slo(SloType.AVAILABILITY, 0.999)
    for minutes in range(57, 32, -5):
        await write_traffic(store, SERVICE, OPERATION, requests=1000, at=_ago(minutes=minutes))
    for minutes in range(27, 1, -5):
        await write_traffic(store, SERVICE, OPERATION, requests=1000, errors=20, at=_ago(minutes=minutes))


async def _correlation(agent: ErrorBudgetAgent) -> dict:
    analysis = await agent.reason(await agent.observe())
    [correlation] = analysis["deploy_correlations"]
    return correlation


async def test_the_agent_correlates_burn_with_a_posted_deploy(client, memory_telemetry_store):
    await _burn_after_30_minutes_ago(memory_telemetry_store)
    agent = ErrorBudgetAgent()

    response = await _post(client, version="2.0", deployed_at=_iso(_ago(minutes=30)))

    assert response.status_code == 201
    correlation = await _correlation(agent)
    assert correlation["burn_rate_after"] > correlation["burn_rate_before"]
    assert correlation["is_likely_cause"] is True


async def test_the_agent_correlates_burn_with_a_detected_deploy(memory_telemetry_store, clock):
    await _burn_after_30_minutes_ago(memory_telemetry_store)
    agent = ErrorBudgetAgent()

    await telemetry_ingestion.ingest([_span("1.9", _ago(minutes=40))])
    clock.advance()
    await telemetry_ingestion.ingest([_span("2.0", _ago(minutes=30))])

    [deploy] = await _list()
    assert deploy.source == DeploymentSource.DETECTED
    correlation = await _correlation(agent)
    assert correlation["burn_rate_after"] > correlation["burn_rate_before"]
    assert correlation["is_likely_cause"] is True
