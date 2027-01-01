"""budget_at and peak_burn refuse what they can't answer before reading anything, and the peak's floor is
MIN_LONG_BAD by name. What they count is in tests/telemetry_store/test_contract.py, on every store."""

from __future__ import annotations

import ast
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.slo import moment
from agenttel_server.platform.slo.moment import budget_at, peak_burn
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
    with pytest.raises(ValueError):
        await peak_burn(get_tenant_id(), _slo(), now - HOUR, now + timedelta(seconds=1), now=now)
    assert no_reads.reads == []


async def test_a_span_that_ends_before_it_starts_is_refused(no_reads):
    now = datetime.now(timezone.utc)
    for end in (now - 2 * HOUR, now - 3 * HOUR):
        with pytest.raises(ValueError):
            await peak_burn(get_tenant_id(), _slo(), now - 2 * HOUR, end, now=now)
    assert no_reads.reads == []


async def test_another_tenants_id_is_refused(no_reads):
    now = datetime.now(timezone.utc)
    other = f"{get_tenant_id()}-other"
    with pytest.raises(ValueError):
        await budget_at(other, _slo(), now - HOUR, now=now)
    with pytest.raises(ValueError):
        await peak_burn(other, _slo(), now - 2 * HOUR, now - HOUR, now=now)
    assert no_reads.reads == []


def _counts_against_a_number(node: ast.Compare) -> bool:
    """A comparison of a ``bad`` or ``total`` (a name or an attribute) with a number other than 0."""
    sides = [node.left, *node.comparators]
    counted = any(
        isinstance(side, ast.Name) and side.id in {"bad", "total"}
        or isinstance(side, ast.Attribute) and side.attr in {"bad", "total"}
        for side in sides
    )
    numbered = any(
        isinstance(side, ast.Constant) and isinstance(side.value, (int, float)) and not isinstance(side.value, bool)
        and side.value != 0
        for side in sides
    )
    return counted and numbered


def test_the_peak_floor_is_min_long_bad_by_name():
    tree = ast.parse(Path(moment.__file__).read_text())
    found = [node.lineno for node in ast.walk(tree) if isinstance(node, ast.Compare) and _counts_against_a_number(node)]
    assert found == [], f"moment.py compares a count with a number at lines {found}: use MIN_LONG_BAD"
