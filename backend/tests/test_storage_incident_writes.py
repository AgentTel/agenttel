"""Incident writes that two writers can share.

    append_incident_event   one timeline row, INSERT only: no writer drops another's rows
    update_incident_state   status, severity, resolved_at, context, slo_impact, changed
                            only while the status is still the one the writer read; with
                            raise_severity_only, also only while that raises the severity

save_incident is unchanged: it rewrites the incident's whole timeline from the copy
it is given, which is why writers that share an incident append rows instead.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.models.incident import Incident, IncidentContext, IncidentEvent, Severity
from agenttel_server.platform.context import set_tenant_id
from agenttel_server.platform.storage import storage
from agenttel_server.platform.storage.connection import _DualResult

NOW = datetime(2025, 6, 15, 12, 0, 0, tzinfo=timezone.utc)


def _event(n: int) -> IncidentEvent:
    return IncidentEvent(
        timestamp=NOW + timedelta(minutes=n), source="system", event_type="note",
        description=f"row {n}", data={"n": n},
    )


async def _saved(*rows: IncidentEvent, status: str = "active", severity: Severity = Severity.HIGH) -> Incident:
    incident = Incident(
        id=f"{uuid.uuid4().hex[:8]}-inc", title="High error rate", severity=severity,
        status=status, service_name="payment-service", detected_at=NOW, detected_by="test",
        context=IncidentContext(), timeline=list(rows),
    )
    await storage.save_incident(incident)
    return incident


async def _stored(incident_id: str) -> Incident:
    incident = await storage.get_incident(incident_id)
    assert incident is not None
    return incident


def _rows(incident: Incident) -> list[str]:
    return [e.description for e in incident.timeline]


async def _event_rows(incident_id: str) -> int:
    """Rows with this incident id in any tenant."""
    async with storage.db.execute(
        "SELECT COUNT(*) FROM incident_events WHERE incident_id = ?", (incident_id,),
    ) as cur:
        row = await cur.fetchone()
    return row[0]


# ---------------------------------------------------------------------------
# append_incident_event
# ---------------------------------------------------------------------------


async def test_append_writes_one_row_and_keeps_the_others():
    incident = await _saved(_event(0), _event(1))

    assert await storage.append_incident_event(incident.id, _event(2)) is True

    stored = await _stored(incident.id)
    assert _rows(stored) == ["row 0", "row 1", "row 2"]
    last = stored.timeline[-1]
    assert (last.timestamp, last.source, last.event_type, last.data) == (
        NOW + timedelta(minutes=2), "system", "note", {"n": 2},
    )
    # The incident itself is as it was saved.
    assert (stored.status, stored.severity, stored.title) == ("active", Severity.HIGH, "High error rate")


async def test_append_for_an_unknown_incident_writes_nothing():
    unknown = f"{uuid.uuid4().hex[:8]}-missing"

    assert await storage.append_incident_event(unknown, _event(0)) is False
    assert await _event_rows(unknown) == 0


async def test_two_appends_at_once_both_land():
    """Any INSERT would pass this; it checks that the append adds rows and never
    replaces them. A state change at the same time is the case below."""
    incident = await _saved(_event(0))

    results = await asyncio.gather(
        storage.append_incident_event(incident.id, _event(1)),
        storage.append_incident_event(incident.id, _event(2)),
    )

    assert results == [True, True]
    assert _rows(await _stored(incident.id)) == ["row 0", "row 1", "row 2"]


async def test_an_append_and_a_state_change_at_once_both_land():
    incident = await _saved(_event(0))

    results = await asyncio.gather(
        storage.append_incident_event(incident.id, _event(1)),
        storage.update_incident_state(incident.id, expected_status="active", status="mitigated"),
    )

    assert results == [True, True]
    stored = await _stored(incident.id)
    assert stored.status == "mitigated"
    assert _rows(stored) == ["row 0", "row 1"]


async def test_a_state_change_never_rewrites_an_incidents_timeline(monkeypatch):
    """A row appended after the state change could have read the incident, and
    before it writes, is still there afterwards.

    The case above can pass by timing alone: the append usually commits before a
    state change would read the timeline. Here the append runs at the state
    change's first write, as it opens a transaction or issues its first INSERT,
    UPDATE or DELETE. A state change that read the incident and saved it back
    would write the timeline from its copy and drop the row.
    """
    incident = await _saved(_event(0))
    db = storage.db
    execute, executemany, transaction = db.execute, db.executemany, db.transaction
    appended: list[bool] = []

    async def append_once() -> None:
        if not appended:
            appended.append(False)  # the append's own INSERT passes through
            appended[0] = await storage.append_incident_event(incident.id, _event(1))

    def is_write(sql: str) -> bool:
        return sql.lstrip().upper().startswith(("INSERT", "UPDATE", "DELETE"))

    def execute_after_append(sql, params=None):
        async def run():
            if is_write(sql):
                await append_once()
            return await execute(sql, params)
        return _DualResult(run())

    async def executemany_after_append(sql, params_seq):
        if is_write(sql):
            await append_once()
        return await executemany(sql, params_seq)

    @contextlib.asynccontextmanager
    async def transaction_after_append():
        await append_once()
        async with transaction() as tx:
            yield tx

    with monkeypatch.context() as patch:
        patch.setattr(db, "execute", execute_after_append)
        patch.setattr(db, "executemany", executemany_after_append)
        patch.setattr(db, "transaction", transaction_after_append)
        changed = await storage.update_incident_state(
            incident.id, expected_status="active", status="mitigated",
        )

    assert appended == [True], "the append ran inside the state change"
    assert changed is True
    stored = await _stored(incident.id)
    assert stored.status == "mitigated"
    assert _rows(stored) == ["row 0", "row 1"]


async def test_save_incident_still_rewrites_the_timeline_from_its_copy():
    """Why writers that share an incident append: a save of a copy read before
    the appends puts the timeline back to that copy."""
    incident = await _saved(_event(0))
    stale = await _stored(incident.id)

    assert await storage.append_incident_event(incident.id, _event(1)) is True
    assert await storage.append_incident_event(incident.id, _event(2)) is True
    assert _rows(await _stored(incident.id)) == ["row 0", "row 1", "row 2"]

    await storage.save_incident(stale)

    assert _rows(await _stored(incident.id)) == ["row 0"]


# ---------------------------------------------------------------------------
# update_incident_state
# ---------------------------------------------------------------------------


async def test_state_changes_when_the_status_is_still_the_expected_one():
    incident = await _saved(_event(0))

    changed = await storage.update_incident_state(
        incident.id, expected_status="active", status="mitigated", severity=Severity.CRITICAL,
    )

    assert changed is True
    stored = await _stored(incident.id)
    assert (stored.status, stored.severity) == ("mitigated", Severity.CRITICAL)
    # Only the named fields change: the timeline and the rest stay.
    assert _rows(stored) == ["row 0"]
    assert (stored.title, stored.resolved_at, stored.detected_at) == ("High error rate", None, NOW)


async def _stale_state_change(incident_id: str) -> bool:
    """A writer that read "active" and now tries to change every field."""
    return await storage.update_incident_state(
        incident_id, expected_status="active", status="resolved", severity="low",
        resolved_at=NOW + timedelta(hours=1),
        context=IncidentContext(whats_happening="stale"), slo_impact={"slo-1": 0.9},
    )


def _assert_untouched_by_the_stale_change(stored: Incident) -> None:
    assert (stored.status, stored.severity, stored.resolved_at) == ("mitigated", Severity.HIGH, None)
    assert stored.context.whats_happening == ""
    assert stored.slo_impact == {}
    assert _rows(stored) == ["row 0"]


async def test_state_is_left_alone_when_the_status_moved():
    incident = await _saved(_event(0))
    # Two writers read "active"; the first one changes it.
    assert await storage.update_incident_state(
        incident.id, expected_status="active", status="mitigated",
    ) is True

    assert await _stale_state_change(incident.id) is False
    _assert_untouched_by_the_stale_change(await _stored(incident.id))


async def test_state_is_left_alone_when_a_save_moved_the_status():
    incident = await _saved(_event(0))
    # The status moves through save_incident, as a writer that saves its copy does.
    await storage.save_incident(incident.model_copy(update={"status": "mitigated"}))

    assert await _stale_state_change(incident.id) is False
    _assert_untouched_by_the_stale_change(await _stored(incident.id))


async def test_two_state_changes_from_the_same_status_at_once_one_wins():
    """Both writers read "active" and write at the same moment on two connections:
    the row lock makes the second re-check the status, so exactly one lands."""
    incident = await _saved(_event(0))

    results = await asyncio.gather(
        storage.update_incident_state(incident.id, expected_status="active", status="mitigated"),
        storage.update_incident_state(incident.id, expected_status="active", status="resolved"),
    )

    assert sorted(results) == [False, True]
    winner = "mitigated" if results[0] else "resolved"
    stored = await _stored(incident.id)
    assert stored.status == winner
    assert _rows(stored) == ["row 0"]


async def test_state_of_an_unknown_incident_changes_nothing():
    assert await storage.update_incident_state(
        f"{uuid.uuid4().hex[:8]}-missing", expected_status="active", status="resolved",
    ) is False


async def test_resolved_at_is_set_kept_and_cleared():
    incident = await _saved()
    resolved_at = NOW + timedelta(hours=1)

    assert await storage.update_incident_state(
        incident.id, expected_status="active", status="resolved", resolved_at=resolved_at,
    ) is True
    assert (await _stored(incident.id)).resolved_at == resolved_at

    # Left out, it stays.
    assert await storage.update_incident_state(
        incident.id, expected_status="resolved", severity=Severity.LOW,
    ) is True
    stored = await _stored(incident.id)
    assert (stored.status, stored.severity, stored.resolved_at) == ("resolved", Severity.LOW, resolved_at)

    # None clears it.
    assert await storage.update_incident_state(
        incident.id, expected_status="resolved", status="active", resolved_at=None,
    ) is True
    stored = await _stored(incident.id)
    assert (stored.status, stored.resolved_at) == ("active", None)


async def test_context_and_slo_impact_change_only_when_given():
    incident = await _saved()

    assert await storage.update_incident_state(
        incident.id, expected_status="active",
        context=IncidentContext(whats_happening="errors on checkout", blast_radius=["cart"]),
        slo_impact={"slo-1": 0.25},
    ) is True
    stored = await _stored(incident.id)
    assert stored.status == "active"
    assert stored.context.whats_happening == "errors on checkout"
    assert stored.context.blast_radius == ["cart"]
    assert stored.slo_impact == {"slo-1": 0.25}

    assert await storage.update_incident_state(incident.id, expected_status="active", status="mitigated") is True
    stored = await _stored(incident.id)
    assert stored.context.whats_happening == "errors on checkout"
    assert stored.slo_impact == {"slo-1": 0.25}


async def test_a_call_that_changes_nothing_still_says_the_status_matched():
    """True means the status was still the expected one, not that a value differs."""
    incident = await _saved(_event(0))

    assert await storage.update_incident_state(incident.id, expected_status="active") is True
    assert await storage.update_incident_state(
        incident.id, expected_status="active", severity=Severity.HIGH,
    ) is True

    stored = await _stored(incident.id)
    assert (stored.status, stored.severity, stored.resolved_at) == ("active", Severity.HIGH, None)
    assert _rows(stored) == ["row 0"]


async def test_only_the_status_is_compared_so_other_fields_go_to_the_last_writer():
    incident = await _saved()

    assert await storage.update_incident_state(
        incident.id, expected_status="active", context=IncidentContext(whats_happening="first"),
    ) is True
    assert await storage.update_incident_state(
        incident.id, expected_status="active", context=IncidentContext(whats_happening="second"),
    ) is True

    assert (await _stored(incident.id)).context.whats_happening == "second"


async def test_a_severity_outside_the_set_is_refused_before_any_write():
    incident = await _saved()

    with pytest.raises(ValueError):
        await storage.update_incident_state(incident.id, expected_status="active", severity="urgent")

    assert (await _stored(incident.id)).severity == Severity.HIGH


# ---------------------------------------------------------------------------
# update_incident_state with raise_severity_only
# ---------------------------------------------------------------------------


async def test_a_raise_only_change_lands_when_it_raises_the_severity():
    incident = await _saved(_event(0))

    assert await storage.update_incident_state(
        incident.id, expected_status="active", severity=Severity.CRITICAL, raise_severity_only=True,
    ) is True

    stored = await _stored(incident.id)
    assert (stored.status, stored.severity) == ("active", Severity.CRITICAL)
    assert _rows(stored) == ["row 0"]


async def test_a_raise_only_change_can_change_the_status_too():
    incident = await _saved(severity=Severity.MEDIUM)

    assert await storage.update_incident_state(
        incident.id, expected_status="active", status="mitigated", severity="high", raise_severity_only=True,
    ) is True

    stored = await _stored(incident.id)
    assert (stored.status, stored.severity) == ("mitigated", Severity.HIGH)


@pytest.mark.parametrize("severity", [Severity.HIGH, Severity.MEDIUM, Severity.LOW])
async def test_a_raise_only_change_that_would_keep_or_lower_the_severity_writes_nothing(severity):
    incident = await _saved(_event(0))  # high

    assert await storage.update_incident_state(
        incident.id, expected_status="active", status="mitigated", severity=severity,
        resolved_at=NOW, context=IncidentContext(whats_happening="stale"), slo_impact={"slo-1": 0.9},
        raise_severity_only=True,
    ) is False

    stored = await _stored(incident.id)
    assert (stored.status, stored.severity, stored.resolved_at) == ("active", Severity.HIGH, None)
    assert stored.context.whats_happening == ""
    assert stored.slo_impact == {}
    assert _rows(stored) == ["row 0"]


async def test_a_raise_decided_on_an_older_severity_never_lowers_one_raised_meanwhile():
    """Two writers read "medium"; one raises it to critical first. The other's raise to high, decided on
    "medium", writes nothing."""
    incident = await _saved(severity=Severity.MEDIUM)
    assert await storage.update_incident_state(
        incident.id, expected_status="active", severity=Severity.CRITICAL, raise_severity_only=True,
    ) is True

    assert await storage.update_incident_state(
        incident.id, expected_status="active", severity=Severity.HIGH, raise_severity_only=True,
    ) is False

    assert (await _stored(incident.id)).severity == Severity.CRITICAL


async def test_without_raise_severity_only_a_stale_raise_still_lowers_the_severity():
    """The default compares the status only (as before): the last write wins."""
    incident = await _saved(severity=Severity.MEDIUM)
    assert await storage.update_incident_state(incident.id, expected_status="active", severity=Severity.CRITICAL)

    assert await storage.update_incident_state(incident.id, expected_status="active", severity=Severity.HIGH) is True

    assert (await _stored(incident.id)).severity == Severity.HIGH


async def test_two_raise_only_changes_at_once_leave_the_higher_severity():
    """Both writers read "medium" and raise at the same moment on two connections: whichever lands first,
    the row lock makes the other compare again, so the higher severity always stands."""
    incident = await _saved(severity=Severity.MEDIUM)

    results = await asyncio.gather(
        storage.update_incident_state(
            incident.id, expected_status="active", severity=Severity.HIGH, raise_severity_only=True,
        ),
        storage.update_incident_state(
            incident.id, expected_status="active", severity=Severity.CRITICAL, raise_severity_only=True,
        ),
    )

    assert results[1] is True  # nothing is above critical
    assert (await _stored(incident.id)).severity == Severity.CRITICAL


async def test_a_raise_only_change_still_needs_the_status_read():
    incident = await _saved()
    assert await storage.update_incident_state(incident.id, expected_status="active", status="mitigated") is True

    assert await storage.update_incident_state(
        incident.id, expected_status="active", severity=Severity.CRITICAL, raise_severity_only=True,
    ) is False

    stored = await _stored(incident.id)
    assert (stored.status, stored.severity) == ("mitigated", Severity.HIGH)


async def test_raise_severity_only_without_a_severity_is_refused_before_any_write():
    incident = await _saved()

    with pytest.raises(ValueError):
        await storage.update_incident_state(
            incident.id, expected_status="active", status="resolved", raise_severity_only=True,
        )

    assert (await _stored(incident.id)).status == "active"


# ---------------------------------------------------------------------------
# Tenants
# ---------------------------------------------------------------------------


async def test_neither_write_reaches_another_tenants_incident(isolated_test_tenant):
    """Incident ids are unique across tenants, so another tenant can only name
    this tenant's id: both writes see no incident and change nothing."""
    incident = await _saved(_event(0))
    other = f"test_{uuid.uuid4().hex[:8]}"

    set_tenant_id(other)
    try:
        assert await storage.get_incident(incident.id) is None
        assert await storage.append_incident_event(incident.id, _event(1)) is False
        assert await storage.update_incident_state(
            incident.id, expected_status="active", status="resolved", resolved_at=NOW,
        ) is False
        assert await storage.update_incident_state(
            incident.id, expected_status="active", severity=Severity.CRITICAL, raise_severity_only=True,
        ) is False
    finally:
        set_tenant_id(isolated_test_tenant)

    stored = await _stored(incident.id)
    assert _rows(stored) == ["row 0"]
    assert (stored.status, stored.resolved_at, stored.severity) == ("active", None, Severity.HIGH)
    assert await _event_rows(incident.id) == 1
