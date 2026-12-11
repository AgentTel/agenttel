"""Retention policy tests — cleanup of old data."""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from prometheus_client import REGISTRY

from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.telemetry_store import SpanRecord, kept_from
from agenttel_server.platform import prometheus
from agenttel_server.platform import retention as retention_module
from agenttel_server.platform.retention import (
    ControlPlaneRetention,
    RetentionPassError,
    retention_policy,
)
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.memory import MemoryTelemetryStore


def _span(end: datetime) -> SpanRecord:
    return SpanRecord(
        trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], service_name="svc",
        operation_name="op", start_time=end, end_time=end, duration_ms=1.0,
    )


async def test_cleanup_leaves_telemetry_to_the_store(setup_storage):
    """Control-plane tables only: spans, logs and metric points expire through the telemetry store."""
    results = await retention_policy.cleanup(storage.db)
    assert {"metrics_timeseries", "telemetry_events", "spans"}.isdisjoint(results)
    assert {"audit_entries", "notification_history", "health_scores"} <= set(results)


async def test_a_pass_expires_telemetry_through_the_store(setup_storage, isolated_test_tenant):
    store = MemoryTelemetryStore()
    now = datetime.now(timezone.utc)
    old, fresh = _span(now - timedelta(days=30)), _span(now - timedelta(hours=1))
    await store.write_spans(isolated_test_tenant, [old, fresh])
    original = telemetry_store.backend
    telemetry_store.set_backend(store)
    try:
        await retention_policy.run_pass(storage.db)
    finally:
        telemetry_store.set_backend(original)
    assert await store.get_trace(isolated_test_tenant, old.trace_id) == []
    assert len(await store.get_trace(isolated_test_tenant, fresh.trace_id)) == 1


async def test_the_first_pass_runs_minutes_after_start_not_a_day(monkeypatch):
    """A stack restarted daily used to never reach its first pass."""
    delays: list[float] = []
    passes: list[bool] = []

    async def fake_sleep(seconds):
        delays.append(seconds)
        if len(delays) > 2:
            raise asyncio.CancelledError

    async def fake_pass(db):
        passes.append(True)

    monkeypatch.setattr(retention_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(retention_policy, "run_pass", fake_pass)
    await retention_policy.run_periodic(None, interval_hours=24)
    assert delays == [retention_module.FIRST_PASS_DELAY_SEC, 24 * 3600, 24 * 3600]
    assert len(passes) == 2


async def test_cleanup_handles_empty_tables(setup_storage):
    """Cleanup should handle empty tables gracefully."""
    db = storage.db
    # The shared testcontainer is never truly empty, but cleanup must not
    # raise and must return non-negative integer counts for known tables.
    results = await retention_policy.cleanup(db)
    assert isinstance(results.get("telemetry_events", 0), int)
    assert results.get("telemetry_events", 0) >= 0


async def test_get_table_sizes(setup_storage):
    """Table sizes should return row counts for known tables."""
    sizes = await retention_policy.get_table_sizes(storage.db)
    assert "services" in sizes
    assert "metrics_timeseries" in sizes
    assert "telemetry_events" in sizes
    assert all(isinstance(v, int) for v in sizes.values())


async def test_read_markers_go_with_their_notifications(setup_storage, isolated_test_tenant):
    """A user's read marker outlived its notification: a row per user per notification, forever."""
    db = storage.db
    kept, gone = f"n-{uuid.uuid4().hex[:8]}", f"n-{uuid.uuid4().hex[:8]}"
    await db.execute(
        """INSERT INTO notification_history (id, tenant_id, channel_type, recipient, subject, created_at)
           VALUES (?, ?, 'in_app', 'team', 'still here', ?)""",
        (kept, isolated_test_tenant, datetime.now(timezone.utc).isoformat()),
    )
    for notification_id in (kept, gone):
        await db.execute(
            "INSERT INTO notification_reads (tenant_id, user_id, notification_id) VALUES (?, 'u1', ?)",
            (isolated_test_tenant, notification_id),
        )
    await db.commit()

    results = await retention_policy.cleanup(db, tenant_id=isolated_test_tenant)

    cursor = await db.execute(
        "SELECT notification_id FROM notification_reads WHERE tenant_id = ?", (isolated_test_tenant,),
    )
    assert [row[0] for row in await cursor.fetchall()] == [kept]
    assert results["notification_reads"] == 1


# ---------------------------------------------------------------------------
# A self-hosted install follows its settings, with real rows and a real pass.
# ---------------------------------------------------------------------------


@pytest.fixture
def core_only(monkeypatch):
    """The core's own behaviour, also when the suite runs with plugins installed."""
    monkeypatch.setattr(retention_policy, "_tenant_retention", None)
    return monkeypatch


async def _full_pass(store: MemoryTelemetryStore | None = None) -> None:
    original = telemetry_store.backend
    telemetry_store.set_backend(store or MemoryTelemetryStore())
    try:
        await retention_policy.run_pass(storage.db)
    finally:
        telemetry_store.set_backend(original)


async def _tenant() -> str:
    tenant_id = f"ret-{uuid.uuid4().hex[:10]}"
    await storage.save_tenant(tenant_id, tenant_id, tenant_id, _ago(0))
    return tenant_id


def _ago(days: float) -> str:
    return (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()


async def _notification(tenant_id: str, days_old: float) -> str:
    row_id = f"n-{uuid.uuid4().hex[:12]}"
    await storage.db.execute(
        """INSERT INTO notification_history (id, tenant_id, channel_type, recipient, subject, created_at)
           VALUES (?, ?, 'in_app', 'team', 'aged', ?)""",
        (row_id, tenant_id, _ago(days_old)),
    )
    return row_id


async def _audit(tenant_id: str, days_old: float) -> str:
    row_id = f"a-{uuid.uuid4().hex[:12]}"
    await storage.db.execute(
        """INSERT INTO audit_entries (id, tenant_id, agent_id, action_type, status, timestamp)
           VALUES (?, ?, 'slo-agent', 'aged', 'ok', ?)""",
        (row_id, tenant_id, _ago(days_old)),
    )
    return row_id


async def _health_score(tenant_id: str, days_old: float) -> str:
    service = f"s-{uuid.uuid4().hex[:12]}"
    await storage.db.execute(
        """INSERT INTO health_scores (service_name, tenant_id, overall_score, status, computed_at)
           VALUES (?, ?, 1.0, 'ok', ?)""",
        (service, tenant_id, _ago(days_old)),
    )
    return service


async def _ids(tenant_id: str, table: str, column: str = "id") -> set[str]:
    cursor = await storage.db.execute(f"SELECT {column} FROM {table} WHERE tenant_id = ?", (tenant_id,))
    return {row[0] for row in await cursor.fetchall()}


async def _assert_defaults_hold(tenant_id: str) -> None:
    """Rows either side of each default: 30 days for notifications, 90 for scores, 365 for audit."""
    kept_note, gone_note = await _notification(tenant_id, 29), await _notification(tenant_id, 31)
    kept_score, gone_score = await _health_score(tenant_id, 89), await _health_score(tenant_id, 91)
    kept_audit, gone_audit = await _audit(tenant_id, 364), await _audit(tenant_id, 366)
    await storage.db.commit()

    await _full_pass()

    notes = await _ids(tenant_id, "notification_history")
    scores = await _ids(tenant_id, "health_scores", "service_name")
    audits = await _ids(tenant_id, "audit_entries")
    assert kept_note in notes and gone_note not in notes
    assert kept_score in scores and gone_score not in scores
    assert kept_audit in audits and gone_audit not in audits


async def test_the_default_tenant_follows_the_settings(setup_storage, core_only):
    """A single-tenant install runs on the default tenant."""
    await storage.ensure_default_tenant()
    await _assert_defaults_hold("default")


async def test_week_and_month_old_rows_survive_a_pass(setup_storage, core_only):
    """A notification 8 days old and a health score 31 days old, with the read marker still pointing at
    the notification, survive a pass."""
    tenant_id = await _tenant()
    note, score = await _notification(tenant_id, 8), await _health_score(tenant_id, 31)
    await storage.db.execute(
        "INSERT INTO notification_reads (tenant_id, user_id, notification_id) VALUES (?, 'u1', ?)",
        (tenant_id, note),
    )
    await storage.db.commit()

    await _full_pass()

    assert note in await _ids(tenant_id, "notification_history")
    assert score in await _ids(tenant_id, "health_scores", "service_name")
    assert note in await _ids(tenant_id, "notification_reads", "notification_id")


async def test_a_pass_follows_what_the_operator_set(setup_storage, core_only):
    core_only.setattr(settings, "retention_event_days", 3)
    core_only.setattr(settings, "retention_rollup_days", 400)
    core_only.setattr(settings, "retention_audit_days", 1000)
    tenant_id = await _tenant()
    kept_note, _ = await _notification(tenant_id, 2), await _notification(tenant_id, 4)
    kept_score, _ = await _health_score(tenant_id, 399), await _health_score(tenant_id, 401)
    kept_audit, _ = await _audit(tenant_id, 999), await _audit(tenant_id, 1001)
    await storage.db.commit()

    await _full_pass()

    assert await _ids(tenant_id, "notification_history") == {kept_note}
    assert await _ids(tenant_id, "health_scores", "service_name") == {kept_score}
    assert await _ids(tenant_id, "audit_entries") == {kept_audit}


@pytest.mark.parametrize("value", [0, -1])
async def test_zero_keeps_control_plane_rows_forever(setup_storage, core_only, value):
    core_only.setattr(settings, "retention_event_days", value)
    core_only.setattr(settings, "retention_rollup_days", value)
    core_only.setattr(settings, "retention_audit_days", value)
    tenant_id = await _tenant()
    note, score, audit = (
        await _notification(tenant_id, 4000), await _health_score(tenant_id, 4000), await _audit(tenant_id, 4000),
    )
    await storage.db.commit()

    results = await retention_policy.cleanup(storage.db, tenant_id=tenant_id)

    assert await _ids(tenant_id, "notification_history") == {note}
    assert await _ids(tenant_id, "health_scores", "service_name") == {score}
    assert await _ids(tenant_id, "audit_entries") == {audit}
    assert results["audit_entries"] == results["health_scores"] == results["notification_history"] == 0


async def test_a_setting_too_large_for_a_date_deletes_nothing(setup_storage, core_only):
    core_only.setattr(settings, "retention_audit_days", 10**8)
    tenant_id = await _tenant()
    audit = await _audit(tenant_id, 4000)
    await storage.db.commit()

    await retention_policy.cleanup(storage.db, tenant_id=tenant_id)

    assert await _ids(tenant_id, "audit_entries") == {audit}


def test_a_setting_reaching_back_before_1970_keeps_everything():
    """Telemetry's times start in 1970 (OTLP counts from the Unix epoch), so a setting reaching back
    before it, 100 years say, keeps everything, as 0 does; ClickHouse can't take some of those times."""
    now = datetime(2026, 12, 5, 12, tzinfo=timezone.utc)
    assert kept_from(30, now) == now - timedelta(days=30)
    assert kept_from(20_000, now) == now - timedelta(days=20_000)  # 1972
    assert kept_from(21_000, now) is None  # 1969
    assert kept_from(36_500, now) is kept_from(10**8, now) is kept_from(0, now) is kept_from(-1, now) is None
    assert kept_from(21_000, now.replace(tzinfo=None)) is None  # a naive time is taken as UTC


async def test_telemetry_retention_stays_the_operators_whatever_a_plugin_says(setup_storage, core_only):
    """Spans follow RETENTION_RAW_DAYS, even for a tenant a plugin gives one day of control-plane rows."""
    async def one_day(tenant_id: str, configured: ControlPlaneRetention) -> ControlPlaneRetention:
        return configured.model_copy(update={"notification_history_days": 1})

    core_only.setattr(settings, "retention_raw_days", 40)
    retention_policy.set_tenant_retention(one_day)
    tenant_id = await _tenant()
    note = await _notification(tenant_id, 2)
    await storage.db.commit()
    store = MemoryTelemetryStore()
    now = datetime.now(timezone.utc)
    kept, gone = _span(now - timedelta(days=30)), _span(now - timedelta(days=50))
    await store.write_spans(tenant_id, [kept, gone])

    await _full_pass(store)

    assert note not in await _ids(tenant_id, "notification_history")
    assert len(await store.get_trace(tenant_id, kept.trace_id)) == 1
    assert await store.get_trace(tenant_id, gone.trace_id) == []


@pytest.mark.parametrize("value", [0, -1])
async def test_zero_keeps_telemetry_forever_too(setup_storage, core_only, value):
    """The same settings at 0 keep telemetry forever, as they keep the control-plane rows: a pass
    removes no span, metric point or log, whatever its age."""
    for setting in ("retention_raw_days", "retention_event_days", "retention_rollup_days"):
        core_only.setattr(settings, setting, value)
    store, tenant_id = MemoryTelemetryStore(), await _tenant()
    span = _span(datetime.now(timezone.utc) - timedelta(days=4000))
    await store.write_spans(tenant_id, [span])

    await _full_pass(store)

    assert len(await store.get_trace(tenant_id, span.trace_id)) == 1
    assert await store.span_retention_horizon() is None


def _pass_success() -> float:
    return REGISTRY.get_sample_value(
        "agenttel_background_pass_last_success_timestamp_seconds", {"name": "retention"},
    ) or 0.0


async def test_a_pass_is_recorded_as_run_only_when_every_step_succeeded(setup_storage, core_only):
    """As the worker's other passes record theirs: a step that fails, here one tenant's limits, leaves
    the last success where it was while every other step still runs; a pass with none failing sets it."""
    broken, other = await _tenant(), await _tenant()

    async def limits(tenant_id: str, configured: ControlPlaneRetention) -> ControlPlaneRetention:
        if tenant_id == broken:
            raise RuntimeError("no answer")
        return configured

    retention_policy.set_tenant_retention(limits)
    gone = await _notification(other, 31)
    await storage.db.commit()
    store = MemoryTelemetryStore()
    old = _span(datetime.now(timezone.utc) - timedelta(days=40))
    await store.write_spans(other, [old])
    last = _pass_success()

    await _full_pass(store)

    assert _pass_success() == last
    assert gone not in await _ids(other, "notification_history")  # the other tenants' cleanup ran
    assert await store.get_trace(other, old.trace_id) == []  # and so did telemetry's

    retention_policy.set_tenant_retention(None)
    started = time.time()
    await _full_pass(store)
    assert _pass_success() >= started


class _Refusing:
    """The database, where every DELETE from one table fails, as a lock timeout or a dropped connection would."""

    def __init__(self, db, table: str) -> None:
        self._db, self._table = db, table

    async def execute(self, sql: str, params=None):
        if sql.startswith(f"DELETE FROM {self._table} "):
            raise ConnectionError("injected")
        return await self._db.execute(sql, params)

    def __getattr__(self, name: str):
        return getattr(self._db, name)


async def test_a_table_cleanup_cant_clean_stops_no_other_and_the_pass_is_not_recorded(setup_storage, core_only):
    """Each control-plane table is cleaned whatever another did: health scores failing leaves the old
    notifications and audit entries deleted, then cleanup raises naming health_scores, and a pass meeting
    it isn't recorded as run."""
    tenant_id = await _tenant()
    note, score, audit = (
        await _notification(tenant_id, 4000), await _health_score(tenant_id, 4000), await _audit(tenant_id, 4000),
    )
    await storage.db.commit()
    db = _Refusing(storage.db, "health_scores")

    with pytest.raises(RetentionPassError) as raised:
        await retention_policy.cleanup(db, tenant_id=tenant_id)

    assert raised.value.failed == ["health_scores"]
    assert await _ids(tenant_id, "health_scores", "service_name") == {score}
    assert note not in await _ids(tenant_id, "notification_history")
    assert audit not in await _ids(tenant_id, "audit_entries")

    last = _pass_success()
    original = telemetry_store.backend
    telemetry_store.set_backend(MemoryTelemetryStore())
    try:
        await retention_policy.run_pass(db)
    finally:
        telemetry_store.set_backend(original)
    assert _pass_success() == last


async def test_whatever_a_pass_raises_the_next_one_still_runs(monkeypatch):
    """A pass that fails on something other than a step, a bug say, or recording itself (an unwritable
    PROMETHEUS_MULTIPROC_DIR), is logged and not recorded as run, and the scheduler carries on: with no TTL
    on the partitioned ClickHouse tables, one that stopped would leave telemetry to grow until a restart."""
    delays: list[float] = []
    passes: list[int] = []

    async def fake_sleep(seconds):
        delays.append(seconds)
        if len(delays) > 2:
            raise asyncio.CancelledError

    class _Unwritable:
        def labels(self, *labels):
            raise OSError("the metrics directory is read-only")

    async def steps(db) -> list[str]:
        passes.append(len(passes) + 1)
        if len(passes) == 1:
            raise RuntimeError("a bug, not a step that failed")
        monkeypatch.setattr(prometheus, "PASS_LAST_SUCCESS", _Unwritable())  # the second can't record itself
        return []

    monkeypatch.setattr(retention_module.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(retention_policy, "_run_steps", steps)
    last = _pass_success()

    await retention_policy.run_periodic(None, interval_hours=24)

    assert passes == [1, 2]
    assert delays == [retention_module.FIRST_PASS_DELAY_SEC, 24 * 3600, 24 * 3600]
    monkeypatch.undo()
    assert _pass_success() == last


async def test_a_plugin_sets_limits_per_tenant_and_a_failure_deletes_nothing(setup_storage, core_only):
    short, broken, other = await _tenant(), await _tenant(), await _tenant()

    async def limits(tenant_id: str, configured: ControlPlaneRetention) -> ControlPlaneRetention:
        if tenant_id == broken:
            raise RuntimeError("no answer")
        if tenant_id == short:
            return configured.model_copy(update={"notification_history_days": 1})
        return configured

    retention_policy.set_tenant_retention(limits)
    rows = {tenant_id: await _notification(tenant_id, 2) for tenant_id in (short, broken, other)}
    await storage.db.commit()

    await _full_pass()

    assert await _ids(short, "notification_history") == set()
    assert await _ids(broken, "notification_history") == {rows[broken]}
    assert await _ids(other, "notification_history") == {rows[other]}
