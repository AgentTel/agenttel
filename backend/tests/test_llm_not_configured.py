"""Running with no LLM key is a mode, not a failure.

    no LLM_API_KEY ──▶ get_provider() raises LLMNotConfiguredError, builds nothing
                   ──▶ agents fall back to rules, logging at debug
                   ──▶ killswitch untouched, /health says "not_configured"

Before, every agent cycle built a provider, retried a call that could never
authenticate, tripped the killswitch ("LLM killswitch ACTIVATED", a toast in the
UI) and logged a warning with a traceback: 2,561 killswitch lines in four days
on a stack with no key.
"""

from __future__ import annotations

import logging
from datetime import datetime, timezone

import pytest

from agenttel_server.agents.error_budget import ErrorBudgetAgent
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.agent import AgentConfig, AgentStatus
from agenttel_server.models.service import Operation
from agenttel_server.models.slo import SloType
from agenttel_server.platform.llm import base
from agenttel_server.platform.llm.base import (
    LLMNotConfiguredError,
    get_provider,
    get_provider_for_scope,
    log_llm_fallback,
)
from agenttel_server.platform.llm.killswitch import LLMDisabledError, get_killswitch
from agenttel_server.platform.slo import reads
from tests.sli_traffic import OPERATION, SERVICE, save_slo, seed_operation, write_traffic


@pytest.fixture
def built(monkeypatch) -> list[str]:
    """No key, no cached provider; records every provider that gets built."""
    monkeypatch.setattr(settings, "llm_api_key", "")
    monkeypatch.setattr(settings, "llm_background_agents_enabled", True)
    monkeypatch.setattr(base, "_provider", None)
    names: list[str] = []

    def create(name):
        names.append(name)
        return None

    monkeypatch.setattr(base, "_create_provider", create)
    return names


def _running(agent):
    agent.status = AgentStatus.RUNNING
    agent.config = AgentConfig(policy="require-approval")
    return agent


# --- the provider -------------------------------------------------------------------------------


def test_no_key_builds_no_provider(built):
    with pytest.raises(LLMNotConfiguredError):
        get_provider()
    with pytest.raises(LLMNotConfiguredError):
        get_provider_for_scope("background")

    assert built == []
    assert not get_killswitch().status()["disabled"]


def test_not_configured_is_a_disabled_llm():
    """So everything that already treats a switched-off LLM as rules-only does the same."""
    assert isinstance(LLMNotConfiguredError(), LLMDisabledError)


def test_a_key_set_later_is_picked_up(built, monkeypatch):
    monkeypatch.setattr(base, "_create_provider", lambda name: built.append(name) or object())
    with pytest.raises(LLMNotConfiguredError):
        get_provider()

    monkeypatch.setattr(settings, "llm_api_key", "sk-test")  # Settings → LLM resets the provider too
    get_provider()

    assert built == [settings.llm_provider]


# --- logging ------------------------------------------------------------------------------------


def test_a_switched_off_llm_logs_at_debug(caplog):
    log = logging.getLogger("tests.llm_fallback")
    with caplog.at_level(logging.DEBUG, logger=log.name):
        log_llm_fallback(log, "LLM analysis failed", LLMNotConfiguredError())
        log_llm_fallback(log, "LLM analysis failed", LLMDisabledError("killswitch"))
        log_llm_fallback(log, "LLM analysis failed", RuntimeError("HTTP 500"))

    assert [(r.levelno, r.exc_info is not None) for r in caplog.records] == [
        (logging.DEBUG, False), (logging.DEBUG, False), (logging.WARNING, False),
    ]


# --- the agents ---------------------------------------------------------------------------------


async def test_agents_run_on_rules_without_a_key(built, memory_telemetry_store, monkeypatch, caplog, client):
    """A burning SLO and an operation with none: the SLO agent's proposals and the Error Budget
    agent's analysis ask the LLM. (A burning SLO alone asks the SLO agent's LLM nothing.)"""
    monkeypatch.setattr(reads, "_baseline_cache", {})
    await seed_operation()
    await save_slo(SloType.AVAILABILITY, 0.999)
    await write_traffic(memory_telemetry_store, SERVICE, OPERATION, requests=1000, errors=50)
    await storage.save_operation(Operation(name="GET /cart", service_name=SERVICE, last_seen=datetime.now(timezone.utc)))
    await storage.record_metrics(SERVICE, "GET /cart", {
        "error_rate": 0.001, "baseline_error_rate": 0.001, "latency_p99_ms": 100.0, "baseline_latency_p99_ms": 100.0,
        "throughput_rpm": 600.0,
    })

    with caplog.at_level(logging.DEBUG):
        slo_actions = await _running(SloAgent()).run_cycle()
        await _running(ErrorBudgetAgent()).run_cycle()

    assert built == []
    assert not get_killswitch().status()["disabled"]
    llm_warnings = [r.getMessage() for r in caplog.records if r.levelno >= logging.WARNING and "LLM" in r.getMessage()]
    assert llm_warnings == []
    fell_back = {r.name for r in caplog.records if "no LLM API key configured" in r.getMessage()}
    assert fell_back == {"agenttel_server.agents.slo.agent", "agenttel_server.agents.error_budget.agent"}
    # Rules still act: the heuristics' proposals, all submitted; the first compliance report goes out
    # at once (none was sent before).
    assert [a.action_type for a in slo_actions] == ["propose_slo", "propose_slo", "burn_rate_alert", "generate_slo_report"]
    assert (await client.get("/health")).json()["llm"] == "not_configured"
