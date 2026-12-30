"""``AgentMemory.save()`` while other code writes the same memory: no key marked with ``set_sync`` is lost.

The storage here is a stand-in whose write of a held key waits, so each test acts in the middle of a save.
"""

from __future__ import annotations

import asyncio
import copy

import pytest

from agenttel_server.agents import memory as memory_module
from agenttel_server.agents.memory import AgentMemory
from agenttel_server.platform.context import clear_tenant_id, set_tenant_id


class HeldStorage:
    """Agent memory rows by (tenant, key). A write with ``held`` in it waits for ``release``, then fails if told to."""

    def __init__(self) -> None:
        self.rows: dict[tuple[str, str], object] = {}
        self.held: str | None = None
        self.started = asyncio.Event()
        self.release = asyncio.Event()
        self.error: Exception | None = None
        # A read by prefix takes its rows, sets ``reading``, then waits for ``answer``.
        self.reading = asyncio.Event()
        self.answer = asyncio.Event()
        self.answer.set()

    async def save_agent_memory(self, tenant_id: str, agent_id: str, items: dict[str, object]) -> None:
        items = copy.deepcopy(items)
        if self.held in items:
            self.started.set()
            await self.release.wait()
            if self.error is not None:
                raise self.error
        self.rows.update({(tenant_id, key): value for key, value in items.items()})

    async def load_agent_memory(self, agent_id: str, tenant_id: str) -> dict[str, dict[str, object]]:
        return {tenant_id: self._of(tenant_id)}

    async def load_agent_memory_prefix(self, agent_id: str, tenant_id: str, prefix: str) -> dict[str, object]:
        rows = {key: value for key, value in self._of(tenant_id).items() if key.startswith(prefix)}
        self.reading.set()
        await self.answer.wait()
        return rows

    def _of(self, tenant_id: str) -> dict[str, object]:
        return {key: value for (tenant, key), value in self.rows.items() if tenant == tenant_id}


@pytest.fixture
def storage(monkeypatch) -> HeldStorage:
    held = HeldStorage()
    monkeypatch.setattr(memory_module, "_storage", lambda: held)
    return held


@pytest.fixture(autouse=True)
def tenant():
    set_tenant_id("tenant-a")
    yield
    clear_tenant_id()


async def saving(memory: AgentMemory, storage: HeldStorage, key: str) -> asyncio.Task[None]:
    """A save() waiting on its write of ``key``."""
    storage.held = key
    task = asyncio.create_task(memory.save())
    await asyncio.wait_for(storage.started.wait(), 5)
    return task


async def finish(save: asyncio.Task[None], storage: HeldStorage) -> None:
    """Let the waiting write go on, and later writes go straight through."""
    storage.release.set()
    storage.held = None
    await asyncio.wait_for(save, 5)


async def test_a_key_marked_during_a_save_is_written_by_the_next(storage):
    memory = AgentMemory("agent")
    memory.set_sync("first", 1)
    save = await saving(memory, storage, "first")
    memory.set_sync("second", 2)
    await finish(save, storage)
    assert storage.rows == {("tenant-a", "first"): 1}

    await memory.save()
    assert storage.rows == {("tenant-a", "first"): 1, ("tenant-a", "second"): 2}


async def test_a_key_set_again_during_its_own_write_is_written_again(storage):
    memory = AgentMemory("agent")
    memory.set_sync("key", "old")
    save = await saving(memory, storage, "key")
    memory.set_sync("key", "new")
    await finish(save, storage)
    assert storage.rows == {("tenant-a", "key"): "old"}

    await memory.save()
    assert storage.rows == {("tenant-a", "key"): "new"}


async def test_a_write_that_fails_keeps_its_keys_marked(storage):
    memory = AgentMemory("agent")
    memory.set_sync("saved", 1)
    set_tenant_id("tenant-b")
    memory.set_sync("failed", 2)
    storage.error = RuntimeError("no connection")
    save = await saving(memory, storage, "failed")
    memory.set_sync("marked meanwhile", 3)
    with pytest.raises(RuntimeError, match="no connection"):
        await finish(save, storage)
    assert storage.rows == {("tenant-a", "saved"): 1}

    await memory.save()
    assert storage.rows == {
        ("tenant-a", "saved"): 1, ("tenant-b", "failed"): 2, ("tenant-b", "marked meanwhile"): 3,
    }


async def test_a_cancelled_save_keeps_its_keys_marked(storage):
    memory = AgentMemory("agent")
    memory.set_sync("key", 1)
    save = await saving(memory, storage, "key")
    save.cancel()
    with pytest.raises(asyncio.CancelledError):
        await save
    assert storage.rows == {}

    storage.held = None
    await memory.save()
    assert storage.rows == {("tenant-a", "key"): 1}


async def test_one_tenants_save_keeps_another_tenants_marks(storage):
    memory = AgentMemory("agent")
    memory.set_sync("key", "a")
    save = await saving(memory, storage, "key")
    set_tenant_id("tenant-b")
    memory.set_sync("other", "b")
    await finish(save, storage)
    assert storage.rows == {("tenant-a", "key"): "a"}

    await memory.save()
    assert storage.rows == {("tenant-a", "key"): "a", ("tenant-b", "other"): "b"}


async def test_a_waiting_save_doesnt_hold_up_a_set(storage):
    memory = AgentMemory("agent")
    memory.set_sync("slow", 1)
    save = await saving(memory, storage, "slow")
    await asyncio.wait_for(memory.set("quick", 2), 5)
    assert not save.done()
    assert storage.rows == {("tenant-a", "quick"): 2}
    await finish(save, storage)
    assert storage.rows == {("tenant-a", "quick"): 2, ("tenant-a", "slow"): 1}


async def test_reading_stored_keys_again_during_a_save_keeps_the_newer_value(storage):
    storage.rows = {("tenant-a", "limit:x"): "stored", ("tenant-a", "limit:y"): "stored"}
    memory = AgentMemory("agent")
    await memory.ensure_loaded()
    memory.set_sync("limit:x", "newer")
    storage.rows["tenant-a", "limit:y"] = "from another process"
    save = await saving(memory, storage, "limit:x")
    await asyncio.wait_for(memory.reload_prefix("limit:"), 5)
    assert (memory.get("limit:x"), memory.get("limit:y")) == ("newer", "from another process")
    await finish(save, storage)
    await asyncio.wait_for(memory.reload_prefix("limit:"), 5)
    assert memory.get("limit:x") == "newer"


async def test_a_save_that_finishes_during_the_read_keeps_the_newer_value(storage):
    storage.rows = {("tenant-a", "limit:x"): "stored"}
    memory = AgentMemory("agent")
    await memory.ensure_loaded()
    memory.set_sync("limit:x", "newer")
    storage.answer.clear()
    reload = asyncio.create_task(memory.reload_prefix("limit:"))
    await asyncio.wait_for(storage.reading.wait(), 5)
    await memory.save()
    storage.answer.set()
    await asyncio.wait_for(reload, 5)
    assert memory.get("limit:x") == storage.rows["tenant-a", "limit:x"] == "newer"


async def test_a_key_marked_during_the_read_keeps_the_newer_value(storage):
    storage.rows = {("tenant-a", "limit:x"): "stored"}
    memory = AgentMemory("agent")
    await memory.ensure_loaded()
    storage.answer.clear()
    reload = asyncio.create_task(memory.reload_prefix("limit:"))
    await asyncio.wait_for(storage.reading.wait(), 5)
    memory.set_sync("limit:x", "newer")
    storage.answer.set()
    await asyncio.wait_for(reload, 5)
    assert memory.get("limit:x") == "newer"

    await memory.save()
    assert storage.rows["tenant-a", "limit:x"] == "newer"
