"""An agent's settings are the row the tenant saved, in every process.

    api process (agent object restarted, or another replica's edit)
        PATCH / start / stop ──▶ built from the saved row ──▶ agent_settings
        GET ───────────────────▶ reads the saved row
    worker ── reloaded each tick ─▶ the same row

An api process doesn't reload settings, so its agent object can hold none, or old ones. An
edit built from that copy replaced what was saved: a tenant's record-only became
require-approval, and the agent really acted on its next run.
"""

from __future__ import annotations

from collections.abc import Callable

import pytest
from httpx import AsyncClient

from agenttel_server.agents.registry import agent_registry
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.auth.models import Role
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig
from agenttel_server.platform.context import get_tenant_id, set_tenant_id

AGENT = "slo-agent"


@pytest.fixture
def api_copy():
    """The agent object of an api process that restarted: it holds no saved settings."""
    previous = agent_registry.get(AGENT)
    agent = SloAgent()
    agent_registry._agents[AGENT] = agent
    yield agent
    if previous is None:
        agent_registry._agents.pop(AGENT, None)
    else:
        agent_registry._agents[AGENT] = previous


async def _save(config: AgentConfig) -> None:
    await storage.save_agent_settings(get_tenant_id(), AGENT, config, "another process")


async def _saved() -> AgentConfig:
    return (await storage.list_agent_settings(get_tenant_id()))[AGENT]


EDITS: dict[str, Callable] = {
    "interval": lambda client: client.patch(f"/api/agents/{AGENT}/config", json={"loop_interval_seconds": 60}),
    "params": lambda client: client.patch(f"/api/agents/{AGENT}/config", json={"params": {"b": 2}}),
    "enabled": lambda client: client.patch(f"/api/agents/{AGENT}/config", json={"enabled": True}),
    "stop": lambda client: client.post(f"/api/agents/{AGENT}/stop"),
    "start": lambda client: client.post(f"/api/agents/{AGENT}/start"),
}


@pytest.mark.parametrize("edit", list(EDITS))
async def test_an_edit_from_a_stale_copy_keeps_what_was_saved(client: AsyncClient, api_copy, edit):
    await _save(AgentConfig(policy="record-only", loop_interval_seconds=45, params={"a": 1}))

    response = await EDITS[edit](client)

    assert response.status_code == 200
    saved = await _saved()
    assert saved.policy == "record-only"
    assert saved.loop_interval_seconds == (60 if edit == "interval" else 45)
    assert saved.params == ({"a": 1, "b": 2} if edit == "params" else {"a": 1})
    assert saved.enabled == (edit != "stop")


async def test_an_edit_changes_what_this_process_uses_too(client: AsyncClient, api_copy):
    await _save(AgentConfig(policy="record-only"))

    await client.patch(f"/api/agents/{AGENT}/config", json={"loop_interval_seconds": 60})

    assert (api_copy.config.policy, api_copy.config.loop_interval_seconds) == ("record-only", 60)


async def test_an_edit_with_nothing_saved_starts_from_the_defaults(client: AsyncClient, api_copy):
    await client.patch(f"/api/agents/{AGENT}/config", json={"loop_interval_seconds": 60})

    saved = await _saved()
    assert (saved.policy, saved.loop_interval_seconds) == (settings.agent_default_policy, 60)


async def test_the_detail_shows_the_saved_settings(client: AsyncClient, api_copy):
    await _save(AgentConfig(policy="record-only", loop_interval_seconds=45))

    data = (await client.get(f"/api/agents/{AGENT}")).json()["data"]

    assert (data["config"]["policy"], data["config"]["loop_interval_seconds"]) == ("record-only", 45)


async def test_the_list_shows_the_saved_settings(client: AsyncClient, api_copy):
    await _save(AgentConfig(policy="record-only"))

    agents = (await client.get("/api/agents")).json()["data"]

    assert next(a for a in agents if a["id"] == AGENT)["config"]["policy"] == "record-only"


async def test_a_stop_saved_elsewhere_shows_as_stopped(client: AsyncClient, api_copy):
    api_copy.start()
    await _save(AgentConfig(enabled=False))

    data = (await client.get(f"/api/agents/{AGENT}")).json()["data"]

    assert data["status"] == "stopped"


async def test_a_change_saved_elsewhere_shows_on_the_next_read(client: AsyncClient, api_copy):
    await _save(AgentConfig(policy="auto-approve"))
    assert (await client.get(f"/api/agents/{AGENT}")).json()["data"]["config"]["policy"] == "auto-approve"

    await _save(AgentConfig(policy="record-only"))

    assert (await client.get(f"/api/agents/{AGENT}")).json()["data"]["config"]["policy"] == "record-only"


async def test_reading_leaves_another_tenants_settings_alone(client: AsyncClient, api_copy):
    await _save(AgentConfig(policy="record-only"))
    mine = get_tenant_id()
    other = f"{mine}-other"
    set_tenant_id(other)
    try:
        api_copy.config = AgentConfig(policy="auto-approve")
    finally:
        set_tenant_id(mine)

    await client.get(f"/api/agents/{AGENT}")

    set_tenant_id(other)
    try:
        assert api_copy.config.policy == "auto-approve"
    finally:
        set_tenant_id(mine)


async def test_a_read_from_a_signed_in_user_shows_their_tenants_settings(client: AsyncClient, api_copy, as_role):
    """The settings are read for the caller's tenant, so after sign-in has set it."""
    headers = await as_role(Role.OPERATOR)
    await _save(AgentConfig(policy="record-only"))

    response = await client.get(f"/api/agents/{AGENT}", headers=headers)

    assert response.json()["data"]["config"]["policy"] == "record-only"


async def test_a_failed_read_shows_the_last_ones(client: AsyncClient, api_copy, monkeypatch):
    api_copy.config = AgentConfig(policy="auto-approve")

    async def fails() -> None:
        raise RuntimeError("the database blinked")

    monkeypatch.setattr(agent_registry, "load_saved_settings", fails)

    response = await client.get(f"/api/agents/{AGENT}")

    assert response.status_code == 200
    assert response.json()["data"]["config"]["policy"] == "auto-approve"
