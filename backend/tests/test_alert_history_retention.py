"""The alert history's retention: rows go by the age of their change, 90 days by default
(RETENTION_ALERT_HISTORY_DAYS), per tenant when a plugin sets a tenant's limits."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.alert_history import AlertChange, AlertHistoryEntry
from agenttel_server.platform.context import get_tenant_id, set_tenant_id
from agenttel_server.platform.retention import (
    ControlPlaneRetention,
    RetentionPassError,
    retention_policy,
)


@pytest.fixture
def core_only(monkeypatch):
    """The core's own limits, also when the suite runs with plugins installed."""
    monkeypatch.setattr(retention_policy, "_tenant_retention", None)
    return monkeypatch


async def _tenant() -> str:
    tenant_id = f"ah-{uuid.uuid4().hex[:10]}"
    await storage.save_tenant(tenant_id, tenant_id, tenant_id, datetime.now(timezone.utc).isoformat())
    return tenant_id


async def _change(tenant_id: str, days_old: float) -> str:
    key = f"slo-{uuid.uuid4().hex[:8]}:critical"
    me = get_tenant_id()
    set_tenant_id(tenant_id)
    try:
        assert await storage.record_alert_change(AlertHistoryEntry(
            source="slo-agent", alert_key=key, change=AlertChange.FIRED,
            changed_at=datetime.now(timezone.utc) - timedelta(days=days_old),
        ))
    finally:
        set_tenant_id(me)
    return key


async def _keys(tenant_id: str) -> set[str]:
    me = get_tenant_id()
    set_tenant_id(tenant_id)
    try:
        return {row.alert_key for row in await storage.list_alert_history(limit=1000)}
    finally:
        set_tenant_id(me)


async def test_rows_older_than_90_days_go_and_newer_stay(core_only):
    assert settings.retention_alert_history_days == 90
    tenant_id = await _tenant()
    kept, gone = await _change(tenant_id, 89), await _change(tenant_id, 91)

    results = await retention_policy.cleanup(storage.db, tenant_id=tenant_id)

    assert await _keys(tenant_id) == {kept}
    assert gone not in await _keys(tenant_id)
    assert results["alert_history"] == 1
    assert (await retention_policy.limits(tenant_id)).alert_history_days == 90


async def test_a_setting_of_0_keeps_alert_history_forever(core_only):
    core_only.setattr(settings, "retention_alert_history_days", 0)
    tenant_id = await _tenant()
    old = await _change(tenant_id, 4000)

    results = await retention_policy.cleanup(storage.db, tenant_id=tenant_id)

    assert await _keys(tenant_id) == {old}
    assert results["alert_history"] == 0


async def test_a_plugins_tenant_limits_set_alert_history_per_tenant(core_only):
    short, other = await _tenant(), await _tenant()

    async def limits(tenant_id: str, configured: ControlPlaneRetention) -> ControlPlaneRetention:
        return configured.model_copy(update={"alert_history_days": 1}) if tenant_id == short else configured

    retention_policy.set_tenant_retention(limits)
    rows = {tenant_id: await _change(tenant_id, 2) for tenant_id in (short, other)}

    for tenant_id in (short, other):
        await retention_policy.cleanup(storage.db, tenant_id=tenant_id)

    assert await _keys(short) == set()
    assert await _keys(other) == {rows[other]}
    assert (await retention_policy.limits(other)).alert_history_days == 90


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


async def test_a_failed_alert_history_step_is_named_and_the_other_tables_still_go(core_only):
    tenant_id = await _tenant()
    change = await _change(tenant_id, 4000)
    note = f"n-{uuid.uuid4().hex[:12]}"
    await storage.db.execute(
        """INSERT INTO notification_history (id, tenant_id, channel_type, recipient, subject, created_at)
           VALUES (?, ?, 'in_app', 'team', 'aged', ?)""",
        (note, tenant_id, (datetime.now(timezone.utc) - timedelta(days=4000)).isoformat()),
    )

    with pytest.raises(RetentionPassError) as raised:
        await retention_policy.cleanup(_Refusing(storage.db, "alert_history"), tenant_id=tenant_id)

    assert raised.value.failed == ["alert_history"]
    assert await _keys(tenant_id) == {change}
    cursor = await storage.db.execute("SELECT id FROM notification_history WHERE tenant_id = ?", (tenant_id,))
    assert note not in {row[0] for row in await cursor.fetchall()}
