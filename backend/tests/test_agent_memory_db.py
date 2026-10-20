"""Agent memory in Postgres: survives restarts, one copy per agent, old files imported once.

Tenant isolation of the key-value API: test_agent_tenant_isolation.py.
"""

from __future__ import annotations

import json
import re
import uuid
from pathlib import Path

import pytest

from agenttel_server.agents.memory import (
    AgentMemory,
    import_legacy_files,
    load_registered_memories,
    memory_for,
)
from agenttel_server.agents.registry import agent_registry
from agenttel_server.data.storage import storage
from agenttel_server.platform.context import set_tenant_id


@pytest.fixture
def agent_id() -> str:
    return f"test-agent-{uuid.uuid4().hex[:8]}"


async def test_memory_survives_a_restart(agent_id, isolated_test_tenant):
    before = AgentMemory(agent_id)
    await before.set("baseline", {"p99": 120})
    await before.append_to_list("history", 1)

    after = AgentMemory(agent_id)  # a new process
    await after.load()
    assert after.get("baseline") == {"p99": 120}
    assert after.get("history") == [1]


async def test_appending_before_loading_keeps_what_was_stored(agent_id):
    """A fresh instance appending first must not overwrite the stored list."""
    first = AgentMemory(agent_id)
    await first.append_to_list("events", "a")

    second = AgentMemory(agent_id)  # not loaded
    await second.append_to_list("events", "b")
    assert second.get("events") == ["a", "b"]

    third = AgentMemory(agent_id)
    await third.load()
    assert third.get("events") == ["a", "b"]


async def test_none_is_stored_as_a_value(agent_id):
    memory = AgentMemory(agent_id)
    await memory.set("freeze_active_checkout", None)
    fresh = AgentMemory(agent_id)
    await fresh.load()
    assert fresh.get("freeze_active_checkout", "missing") is None


# --- one copy per agent -----------------------------------------------------------


async def test_memory_for_is_the_registered_agents_own_memory(agent_id):
    class _Agent:
        id = agent_id
        name = agent_id
        memory = AgentMemory(agent_id)

    agent = _Agent()
    agent_registry._agents[agent_id] = agent
    try:
        assert await memory_for(agent_id) is agent.memory
    finally:
        agent_registry._agents.pop(agent_id, None)


async def test_memory_for_an_unregistered_agent_reads_what_was_stored(agent_id):
    await AgentMemory(agent_id).set("latest_report", {"compliance_pct": 98.0})
    memory = await memory_for(agent_id)
    assert memory.get("latest_report") == {"compliance_pct": 98.0}


def test_routes_and_tools_never_construct_their_own_agent_memory():
    """Only an agent's constructor makes its AgentMemory; everything else uses memory_for."""
    root = Path(__file__).resolve().parents[1] / "agenttel_server"
    construction = re.compile(r"(?<![A-Za-z_])AgentMemory\(")
    offenders = [
        f"{path.relative_to(root)}:{n}"
        for path in root.rglob("*.py")
        if path != root / "agents" / "memory.py"  # the class itself and memory_for
        for n, line in enumerate(path.read_text().splitlines(), 1)
        if construction.search(line) and "self.memory = AgentMemory(" not in line
    ]
    assert offenders == [], offenders


# --- importing the old JSON files ---------------------------------------------------


async def test_old_memory_files_are_imported_once_without_overwriting(tmp_path, agent_id):
    tenant = f"t-{uuid.uuid4().hex[:6]}"
    set_tenant_id(tenant)
    await AgentMemory(agent_id).set("kept", "from the database")

    folder = tmp_path / tenant
    folder.mkdir()
    (folder / f"{agent_id}.json").write_text(json.dumps({"kept": "from the file", "imported": [1, 2]}))

    assert await import_legacy_files(tmp_path) == 1
    assert not (folder / f"{agent_id}.json").exists()
    assert (folder / f"{agent_id}.json.imported").exists()
    assert await import_legacy_files(tmp_path) == 0  # second start: nothing left to import

    stored = (await storage.load_agent_memory(agent_id, tenant_id=tenant))[tenant]
    assert stored == {"kept": "from the database", "imported": [1, 2]}


async def test_an_unreadable_file_is_skipped(tmp_path, agent_id):
    folder = tmp_path / "t-broken"
    folder.mkdir()
    (folder / f"{agent_id}.json").write_text("{not json")
    assert await import_legacy_files(tmp_path) == 0
    assert (folder / f"{agent_id}.json").exists()  # left for a person to look at


async def test_startup_imports_files_then_loads_every_registered_agent(tmp_path, agent_id, isolated_test_tenant):
    """What main.py runs before the scheduler starts."""
    await AgentMemory(agent_id).set("from_db", 1)
    folder = tmp_path / isolated_test_tenant
    folder.mkdir()
    (folder / f"{agent_id}.json").write_text(json.dumps({"from_file": 2}))

    class _Agent:
        id = agent_id
        name = agent_id
        display_order = 100
        memory = AgentMemory(agent_id)  # a fresh process: nothing loaded

        @property
        def info(self):
            from agenttel_server.models.agent import AgentInfo
            return AgentInfo(id=agent_id, name=agent_id, description="")

    agent = _Agent()
    agent_registry._agents[agent_id] = agent
    try:
        await load_registered_memories(tmp_path)
    finally:
        agent_registry._agents.pop(agent_id, None)
    assert agent.memory.get("from_db") == 1
    assert agent.memory.get("from_file") == 2

