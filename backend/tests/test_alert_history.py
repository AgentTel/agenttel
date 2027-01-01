"""The alert history: one row per change of an alert, written once per tenant, alert, change and channel.

    record_alert_change(entry) ──▶ True: this call wrote the row
                                └─▶ False: it was there already (the first write wins)
    list_alert_history(...) ──▶ the tenant's rows, newest first
"""

from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from agenttel_server.data.storage import storage
from agenttel_server.models.alert_history import AlertChange, AlertHistoryEntry
from agenttel_server.platform.agent_cycle import cycle_scope, rows_of_cycle
from agenttel_server.platform.context import get_tenant_id, set_tenant_id

AT = datetime(2026, 11, 3, 14, 5, tzinfo=timezone.utc)


def _entry(**changes) -> AlertHistoryEntry:
    fields = {
        "source": "slo-agent", "alert_key": f"slo-{uuid.uuid4().hex[:8]}:critical:{AT.isoformat()}",
        "change": AlertChange.FIRED, "service": "checkout", "severity": "critical",
        "details": {"burn_rate": 20.0}, "changed_at": AT,
    }
    return AlertHistoryEntry(**{**fields, **changes})


def _other_tenant() -> str:
    return f"hist-{uuid.uuid4().hex[:10]}"


async def test_a_change_is_written_once_per_tenant_alert_change_and_channel():
    entry = _entry()

    assert await storage.record_alert_change(entry) is True
    assert await storage.record_alert_change(entry.model_copy(update={"details": {"burn_rate": 99.0}})) is False
    [row] = await storage.list_alert_history(alert_key=entry.alert_key)
    assert row.details == {"burn_rate": 20.0}  # the first write wins

    assert await storage.record_alert_change(entry.model_copy(update={"channel": "slack-1"})) is True
    assert await storage.record_alert_change(entry.model_copy(update={"change": AlertChange.CLEARED})) is True
    assert await storage.record_alert_change(entry.model_copy(update={"source": "another-agent"})) is True
    assert len(await storage.list_alert_history(alert_key=entry.alert_key)) == 4

    mine = get_tenant_id()
    set_tenant_id(_other_tenant())
    try:
        assert await storage.record_alert_change(entry) is True
    finally:
        set_tenant_id(mine)


async def test_writers_at_once_write_one_row():
    entry = _entry()

    wrote = await asyncio.gather(*(storage.record_alert_change(entry) for _ in range(5)))

    assert sorted(wrote) == [False, False, False, False, True]
    assert len(await storage.list_alert_history(alert_key=entry.alert_key)) == 1


async def test_a_tenant_reads_only_its_own_history():
    mine, theirs = _entry(), _entry()
    await storage.record_alert_change(mine)
    me = get_tenant_id()
    set_tenant_id(_other_tenant())
    try:
        await storage.record_alert_change(theirs)
        assert [r.alert_key for r in await storage.list_alert_history()] == [theirs.alert_key]
        assert await storage.list_alert_history(alert_key=mine.alert_key) == []
    finally:
        set_tenant_id(me)
    assert [r.alert_key for r in await storage.list_alert_history()] == [mine.alert_key]


async def test_history_reads_newest_first_and_filters_by_source_alert_service_and_since():
    details = {"burn_rate": 20.5, "window": {"long_window_hours": 1, "short_window_minutes": 5}, "ends": None,
               "names": ["a", "b"], "ok": True}
    fired = _entry(details=details, changed_at=AT.astimezone(timezone(timedelta(hours=2))))
    cleared = fired.model_copy(update={"change": AlertChange.CLEARED, "changed_at": AT + timedelta(minutes=12)})
    other_source = _entry(source="another-agent", changed_at=AT + timedelta(minutes=1))
    other_service = _entry(service="search", changed_at=AT + timedelta(minutes=2))
    for entry in (fired, cleared, other_source, other_service):
        assert await storage.record_alert_change(entry)

    rows = await storage.list_alert_history()
    assert [(r.alert_key, r.change) for r in rows] == [
        (fired.alert_key, AlertChange.CLEARED), (other_service.alert_key, AlertChange.FIRED),
        (other_source.alert_key, AlertChange.FIRED), (fired.alert_key, AlertChange.FIRED),
    ]
    oldest = rows[-1]
    assert oldest.details == details
    assert oldest.changed_at == AT and oldest.changed_at.utcoffset() == timedelta(0)
    assert (oldest.source, oldest.channel, oldest.service, oldest.severity) == ("slo-agent", "", "checkout", "critical")
    assert oldest.id and oldest.recorded_at is not None and oldest.recorded_at.utcoffset() == timedelta(0)

    assert {r.alert_key for r in await storage.list_alert_history(source="another-agent")} == {other_source.alert_key}
    assert [r.change for r in await storage.list_alert_history(alert_key=fired.alert_key)] == [
        AlertChange.CLEARED, AlertChange.FIRED,
    ]
    assert {r.alert_key for r in await storage.list_alert_history(service="search")} == {other_service.alert_key}
    since = await storage.list_alert_history(since=AT + timedelta(minutes=1))
    assert [r.changed_at for r in since] == [AT + timedelta(minutes=m) for m in (12, 2, 1)]
    assert len(await storage.list_alert_history(limit=2)) == 2


@pytest.mark.parametrize(
    "bad",
    [{"change": "opened"}, {"alert_key": ""}, {"source": ""}, {"changed_at": datetime(2026, 11, 3, 14, 5)}],
    ids=["unknown change", "empty key", "empty source", "no time zone"],
)
async def test_an_unknown_change_or_an_empty_key_is_refused_before_storage(bad):
    with pytest.raises(ValidationError):
        _entry(**bad)
    assert await storage.list_alert_history() == []


async def test_a_row_carries_the_cycle_that_wrote_it():
    with cycle_scope("slo-agent", get_tenant_id()) as cycle:
        in_cycle = _entry()
        await storage.record_alert_change(in_cycle)
    asked = _entry()
    with rows_of_cycle("01ASKINGCYCLE"):
        await storage.record_alert_change(asked)
    outside = _entry(cycle_id="not-a-cycle")  # what the entry says is ignored: the running cycle is stamped
    await storage.record_alert_change(outside)

    by_key = {r.alert_key: r for r in await storage.list_alert_history()}
    assert by_key[in_cycle.alert_key].cycle_id == cycle.id
    assert by_key[asked.alert_key].cycle_id == "01ASKINGCYCLE"
    assert by_key[outside.alert_key].cycle_id is None
