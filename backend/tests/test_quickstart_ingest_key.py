"""The backend writes a working ingest key for the demo traffic generator."""

from __future__ import annotations

import asyncio
import stat

import pytest

from agenttel_server.data.storage import storage
from agenttel_server.middleware.ingest_auth import verify_ingest_api_key
from agenttel_server.platform import ingest_keys
from agenttel_server.platform.context import set_tenant_id
from agenttel_server.platform.ingest_keys import (
    QUICKSTART_KEY_NAME,
    ensure_quickstart_ingest_key,
    hash_ingest_key,
)


@pytest.fixture
def auth_on(monkeypatch):
    from agenttel_server.config import settings

    monkeypatch.setattr(settings, "auth_enabled", True)


async def _live_quickstart_keys() -> list[dict]:
    set_tenant_id("default")
    return [k for k in await storage.list_ingest_keys()
            if k["name"] == QUICKSTART_KEY_NAME and not k.get("revoked_at")]


async def test_first_start_writes_a_key_that_ingest_accepts(tmp_path, auth_on):
    path = tmp_path / "quickstart-ingest-key"
    await ensure_quickstart_ingest_key(str(path))

    raw_key = path.read_text().strip()
    assert raw_key.startswith("at_")
    assert stat.S_IMODE(path.stat().st_mode) == 0o644
    ctx = await verify_ingest_api_key(raw_key)
    assert (ctx.tenant_id, ctx.name) == ("default", QUICKSTART_KEY_NAME)


async def test_a_restart_keeps_the_same_key(tmp_path):
    path = tmp_path / "quickstart-ingest-key"
    await ensure_quickstart_ingest_key(str(path))
    first = path.read_text()
    live_before = await _live_quickstart_keys()

    await ensure_quickstart_ingest_key(str(path))

    assert path.read_text() == first
    assert await _live_quickstart_keys() == live_before


async def test_a_revoked_key_is_replaced(tmp_path):
    path = tmp_path / "quickstart-ingest-key"
    await ensure_quickstart_ingest_key(str(path))
    old_key = path.read_text().strip()
    row = await storage.get_ingest_key_by_hash(hash_ingest_key(old_key))
    set_tenant_id("default")
    await storage.revoke_ingest_key(row["id"])

    await ensure_quickstart_ingest_key(str(path))

    new_key = path.read_text().strip()
    assert new_key != old_key
    (live,) = await _live_quickstart_keys()
    assert live["key_prefix"] == new_key[:12]


async def test_workers_starting_together_create_one_key(tmp_path):
    path = tmp_path / "quickstart-ingest-key"
    await asyncio.gather(*(ensure_quickstart_ingest_key(str(path)) for _ in range(4)))
    (live,) = await _live_quickstart_keys()
    assert live["key_prefix"] == path.read_text().strip()[:12]


async def test_an_unwritable_path_changes_nothing_and_does_not_raise(tmp_path):
    before = await _live_quickstart_keys()
    await ensure_quickstart_ingest_key(str(tmp_path / "missing-dir" / "quickstart-ingest-key"))
    assert await _live_quickstart_keys() == before


async def test_the_list_marks_the_demos_key_and_no_other(tmp_path, client, isolated_test_tenant, monkeypatch):
    """A person's key named "quickstart" isn't the demo's; one rotated from the demo's is."""
    monkeypatch.setattr(ingest_keys, "QUICKSTART_TENANT", isolated_test_tenant)
    await ensure_quickstart_ingest_key(str(tmp_path / "ingest-key"))
    mine = (await client.post("/api/data-sources/keys", json={"name": "quickstart", "client_name": "MyApp"})).json()["data"]["key"]["id"]

    async def marked() -> dict[str, object]:
        return {k["id"]: k.get("for_demo") for k in (await client.get("/api/data-sources")).json()["data"]}

    before = await marked()
    [demo] = [key_id for key_id, for_demo in before.items() if for_demo] or [None]
    assert demo is not None and before[mine] is False
    rotated = (await client.post(f"/api/data-sources/keys/{demo}/rotate")).json()["data"]["new_key_id"]
    after = await marked()
    assert (after[demo], after[rotated], after[mine]) == (True, True, False)
