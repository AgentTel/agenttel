"""Saving a service with its dependencies, or an incident with its timeline, is all or nothing."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable
from datetime import datetime, timezone

import asyncpg
import pytest

from agenttel_server.data.storage import storage
from agenttel_server.models.incident import Incident, IncidentContext, IncidentEvent, Severity
from agenttel_server.models.service import Dependency, Service
from agenttel_server.models.telemetry_store import ServiceEdge
from agenttel_server.platform.storage.postgres import PostgresStorage

NOW = datetime(2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
REFUSED = "a NUL: \x00"  # Postgres refuses the statement that carries it


def _service(*targets: str, tier: str = "standard", operation: str = "call") -> Service:
    return Service(
        name="checkout", tier=tier, first_seen=NOW, last_seen=NOW,
        dependencies=[Dependency(source="checkout", target=t, operation=operation) for t in targets],
    )


def _incident(incident_id: str, *events: str, status: str = "active") -> Incident:
    return Incident(
        id=incident_id, title="High error rate", severity=Severity.HIGH, status=status, service_name="checkout",
        detected_at=NOW, detected_by="test", context=IncidentContext(),
        timeline=[IncidentEvent(timestamp=NOW, source="test", event_type="note", description=e) for e in events],
    )


@pytest.fixture
async def small_pool(_containers) -> AsyncIterator[PostgresStorage]:
    """The test database through a pool of 2 connections, so more saves at once than connections."""
    pg = PostgresStorage(_containers["database_url"], min_size=1, max_size=2)
    await pg.initialize(schema=False)
    yield pg
    pg.pool.terminate()


async def _all_finish(saves: list[Awaitable[None]]) -> None:
    tasks = [asyncio.ensure_future(save) for save in saves]
    done, waiting = await asyncio.wait(tasks, timeout=15)
    for task in waiting:
        task.cancel()
    await asyncio.gather(*waiting, return_exceptions=True)
    assert not waiting, f"{len(waiting)} of {len(tasks)} saves never finished"
    assert [task.exception() for task in done if task.exception()] == []


async def test_a_new_service_whose_dependency_fails_to_save_leaves_nothing():
    with pytest.raises(asyncpg.PostgresError):
        await storage.save_service(_service("payments", operation=REFUSED))

    assert await storage.get_service("checkout") is None


async def test_a_service_whose_second_dependency_fails_to_save_is_as_it_was():
    await storage.save_service(_service("payments"))
    changed = _service("orders", "payments", tier="critical")
    changed.dependencies[1].operation = REFUSED

    with pytest.raises(asyncpg.PostgresError):
        await storage.save_service(changed)

    stored = await storage.get_service("checkout")
    assert (stored.tier, [(d.target, d.operation) for d in stored.dependencies]) == ("standard", [("payments", "call")])


async def test_an_incident_whose_timeline_fails_to_save_is_as_it_was():
    incident_id = uuid.uuid4().hex
    await storage.save_incident(_incident(incident_id, "detected", "looked at"))

    with pytest.raises(asyncpg.PostgresError):
        await storage.save_incident(_incident(incident_id, "detected", REFUSED, status="resolved"))

    stored = await storage.get_incident(incident_id)
    assert (stored.status, [e.description for e in stored.timeline]) == ("active", ["detected", "looked at"])


async def test_more_saves_of_one_service_at_once_than_connections_all_finish(small_pool):
    """A save holds one connection: one that held a second would wait here for ever."""
    await _all_finish([small_pool.save_service(_service("orders", "payments")) for _ in range(10)])

    stored = await storage.get_service("checkout")
    assert sorted(d.target for d in stored.dependencies) == ["orders", "payments"]


async def test_saves_of_one_incident_at_once_leave_one_timeline(small_pool):
    incident_id = uuid.uuid4().hex
    await _all_finish([small_pool.save_incident(_incident(incident_id, "detected", "looked at")) for _ in range(10)])

    stored = await storage.get_incident(incident_id)
    assert [e.description for e in stored.timeline] == ["detected", "looked at"]


async def test_saves_that_write_the_same_dependencies_in_other_orders_do_not_deadlock():
    """A service also saves the calls others make to it, and the measured calls write the same rows."""
    calls = [Dependency(source=f"caller-{i}", target="checkout") for i in range(40)]
    edges = [ServiceEdge(source=c.source, target=c.target, calls=1, errors=0) for c in calls]
    for _ in range(5):
        await _all_finish([
            storage.save_service(Service(name="checkout", dependencies=calls)),
            storage.save_service(Service(name="payments", dependencies=calls[::-1])),
            storage.save_measured_dependencies(edges, measured_at=NOW, window_seconds=60),
            storage.save_measured_dependencies(edges[::-1], measured_at=NOW, window_seconds=60),
        ])
