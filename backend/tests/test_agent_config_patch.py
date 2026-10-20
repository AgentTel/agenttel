"""PATCH /api/agents/{id}/config changes only the fields sent; params merge key by key."""

from __future__ import annotations

import pytest
from httpx import AsyncClient

from agenttel_server.agents.registry import agent_registry
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.models.agent import AgentConfig

AGENT = "slo-agent"


@pytest.fixture
def known_config():
    """An SLO agent in the registry with a known, non-default config."""
    registered_here = agent_registry.get(AGENT) is None
    if registered_here:
        agent_registry.register(SloAgent())
    agent = agent_registry.get(AGENT)
    original = agent.config
    agent.config = AgentConfig(
        loop_interval_seconds=120, policy="auto-approve", enabled=True,
        params={"headroom_pct": 10, "min_throughput": 5},
    )
    yield agent
    agent.config = original
    if registered_here:
        agent_registry.unregister(AGENT)


async def _patch(client: AsyncClient, body: dict):
    return await client.patch(f"/api/agents/{AGENT}/config", json=body)


async def test_policy_only_keeps_everything_else(client, known_config):
    resp = await _patch(client, {"policy": "require-approval"})
    assert resp.status_code == 200
    cfg = known_config.config
    assert cfg.policy == "require-approval"
    assert cfg.loop_interval_seconds == 120
    assert cfg.params == {"headroom_pct": 10, "min_throughput": 5}


async def test_params_merge_key_by_key(client, known_config):
    resp = await _patch(client, {"params": {"headroom_pct": 15, "forecast_alerts_enabled": True}})
    assert resp.status_code == 200
    cfg = known_config.config
    assert cfg.params == {"headroom_pct": 15, "min_throughput": 5, "forecast_alerts_enabled": True}
    assert cfg.policy == "auto-approve"


async def test_disabled_is_a_valid_policy(client, known_config):
    assert (await _patch(client, {"policy": "disabled"})).status_code == 200
    assert known_config.config.policy == "disabled"


@pytest.mark.parametrize("body", [
    {"policy": "require_approval"},  # underscores: the old onboarding bug
    {"loop_interval_seconds": 5},
    {"loop_interval_seconds": 7200},
])
async def test_invalid_values_are_rejected_and_nothing_changes(client, known_config, body):
    resp = await _patch(client, body)
    assert resp.status_code == 422
    assert known_config.config.policy == "auto-approve"
    assert known_config.config.loop_interval_seconds == 120


async def test_unknown_agent_is_404(client):
    resp = await client.patch("/api/agents/no-such-agent/config", json={"policy": "disabled"})
    assert resp.status_code == 404
