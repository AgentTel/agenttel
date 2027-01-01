"""budget_at refuses what it can't answer before reading anything. What it counts is in
tests/telemetry_store/test_contract.py, on every store."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo.moment import budget_at
from agenttel_server.platform.telemetry_store import telemetry_store

HOUR = timedelta(hours=1)


class _NoReads:
    """A store any read of which is recorded, and fails."""

    def __init__(self) -> None:
        self.reads: list[str] = []

    def __getattr__(self, name: str):
        self.reads.append(name)
        raise AssertionError(f"read {name}")


@pytest.fixture
def no_reads():
    previous = telemetry_store.backend
    store = _NoReads()
    telemetry_store.set_backend(store)
    yield store
    telemetry_store.set_backend(previous)


def _slo() -> SloDefinition:
    return SloDefinition(
        id=str(uuid.uuid4()), name="n", service_name="svc", operation_name="op",
        slo_type=SloType.AVAILABILITY, target=0.999, window_days=30,
    )


async def test_a_moment_after_now_is_refused(no_reads):
    now = datetime.now(timezone.utc)
    with pytest.raises(ValueError):
        await budget_at(get_tenant_id(), _slo(), now + timedelta(seconds=1), now=now)
    assert no_reads.reads == []


async def test_another_tenants_id_is_refused(no_reads):
    now = datetime.now(timezone.utc)
    other = f"{get_tenant_id()}-other"
    with pytest.raises(ValueError):
        await budget_at(other, _slo(), now - HOUR, now=now)
    assert no_reads.reads == []

