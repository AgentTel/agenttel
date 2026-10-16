"""Agent framework tests."""

from __future__ import annotations

from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.agents.registry import AgentRegistry
from agenttel_server.agents.slo import SloAgent
from agenttel_server.models.agent import AgentStatus


def test_plugins_build_all_agents():
    import agenttel_server.main  # noqa: F401 — importing the app loads the plugins
    from agenttel_server.plugins import build_agents

    registry = AgentRegistry()
    build_agents(registry)
    agents = registry.list_all()
    names = {a.name for a in agents}
    assert "SLO Agent" in names
    assert "Error Budget Agent" in names


def test_start_stop_agent():
    registry = AgentRegistry()
    agent = SloAgent()
    registry.register(agent)

    assert agent.status == AgentStatus.STOPPED
    registry.start_agent("slo-agent")
    assert agent.status == AgentStatus.RUNNING
    registry.stop_agent("slo-agent")
    assert agent.status == AgentStatus.STOPPED


def test_running_agents():
    registry = AgentRegistry()
    slo = SloAgent()
    eb = ErrorBudgetAgent()
    registry.register(slo)
    registry.register(eb)

    assert len(registry.running_agents) == 0
    slo.start()
    assert len(registry.running_agents) == 1
    eb.start()
    assert len(registry.running_agents) == 2


def test_agent_info():
    agent = SloAgent()
    info = agent.info
    assert info.id == "slo-agent"
    assert info.status == AgentStatus.STOPPED
    assert info.recent_actions == []
