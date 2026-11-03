"""Tests for Wave 4: Deploy and incident correlation wiring in Error Budget Agent.

Verifies that correlate_burn_with_deploys() and correlate_burn_with_incidents()
are properly called from the Error Budget Agent's reason() method, and that
deploy-correlated warnings are generated in decide().
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.data.storage import storage
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.platform.telemetry_store import telemetry_store
from tests.sli_traffic import write_history, write_traffic


async def _seed_for_eb(
    svc_name: str = "payment-service",
    error_rate: float = 0.05,
) -> None:
    """Seed a service + SLO + metrics for Error Budget Agent tests.

    Suffix slo_id with uuid because ``slos.id`` is a global PRIMARY KEY and
    ``ON CONFLICT(id)`` does not refresh ``tenant_id`` — reusing the same
    literal id across tests would leave the row under the first test's
    tenant and make subsequent ``list_slos()`` calls return empty.
    """
    svc = Service(
        name=svc_name,
        tier="critical",
        first_seen=datetime.now(timezone.utc) - timedelta(days=30),  # steady: past warming up (#199)
        last_seen=datetime.now(timezone.utc),
    )
    await storage.save_service(svc)

    op = Operation(
        name="POST /api/payments",
        service_name=svc_name,
        last_seen=datetime.now(timezone.utc),
    )
    await storage.save_operation(op)
    await storage.record_metrics(svc_name, "POST /api/payments", {
        "error_rate": error_rate,
        "latency_p99_ms": 200.0,
        "throughput_rpm": 500.0,
    })
    await write_history(telemetry_store, svc_name, "POST /api/payments")
    await write_traffic(
        telemetry_store, svc_name, "POST /api/payments",
        requests=10_000, errors=10_000 * error_rate, latency_ms=200.0,
    )

    slo = SloDefinition(
        id=f"slo-w4-1-{uuid.uuid4().hex[:8]}",
        name="payment-avail",
        service_name=svc_name,
        operation_name="POST /api/payments",
        slo_type=SloType.AVAILABILITY,
        target=0.999,
        window_days=30,
        created_at=datetime.now(timezone.utc) - timedelta(days=1),
    )
    await storage.save_slo(slo)


async def test_reason_includes_deploy_correlations():
    """reason() includes deploy_correlations in its output when deploy data exists."""
    await _seed_for_eb(error_rate=0.08)
    agent = ErrorBudgetAgent()

    # Seed deploy events and burn rate history into memory
    now = datetime.now(timezone.utc)
    await agent.memory.set("deploy_events", [
        {
            "service": "payment-service",
            "version": "2.3.1",
            "deployed_at": (now - timedelta(minutes=30)).isoformat(),
        },
    ])
    # Seed burn history showing spike after deploy
    burn_history = [
        {"burn_rate": 0.5, "timestamp": (now - timedelta(minutes=60)).isoformat()},
        {"burn_rate": 0.6, "timestamp": (now - timedelta(minutes=45)).isoformat()},
        {"burn_rate": 2.0, "timestamp": (now - timedelta(minutes=15)).isoformat()},
        {"burn_rate": 2.5, "timestamp": now.isoformat()},
    ]
    await agent.memory.set("burn_rate_history_payment-service", burn_history)

    obs = await agent.observe()
    assert "deploy_events" in obs
    assert len(obs["deploy_events"]) == 1

    # Use heuristic fallback (no LLM) to isolate the correlation wiring
    mock_llm = AsyncMock()
    mock_llm.analyze = AsyncMock(side_effect=Exception("LLM unavailable"))
    with patch("agenttel_server.agents.error_budget.agent.get_provider_for_scope", return_value=mock_llm):
        analysis = await agent.reason(obs)

    assert "deploy_correlations" in analysis
    assert isinstance(analysis["deploy_correlations"], list)
    # Should find a correlation for the payment-service deploy
    if analysis["deploy_correlations"]:
        corr = analysis["deploy_correlations"][0]
        assert corr["deploy_service"] == "payment-service"
        assert corr["deploy_version"] == "2.3.1"


async def test_reason_includes_incident_correlations():
    """reason() includes incident_correlations when incident data exists."""
    await _seed_for_eb(error_rate=0.08)
    agent = ErrorBudgetAgent()

    now = datetime.now(timezone.utc)
    # Seed incident data (from pub/sub _on_incident_created handler)
    await agent.memory.set("event_incidents", [
        {
            "source": "responder-agent",
            "data": {
                "incident_id": "inc-1",
                "title": "Payment errors spike",
                "service": "payment-service",
                "detected_at": (now - timedelta(hours=1)).isoformat(),
            },
            "timestamp": now.isoformat(),
        },
    ])
    # Seed burn history
    burn_history = [
        {"burn_rate": 0.3, "timestamp": (now - timedelta(hours=2)).isoformat()},
        {"burn_rate": 2.0, "timestamp": (now - timedelta(minutes=30)).isoformat()},
        {"burn_rate": 2.5, "timestamp": now.isoformat()},
    ]
    await agent.memory.set("burn_rate_history_payment-service", burn_history)

    obs = await agent.observe()
    assert "event_incidents" in obs
    assert len(obs["event_incidents"]) == 1

    mock_llm = AsyncMock()
    mock_llm.analyze = AsyncMock(side_effect=Exception("LLM unavailable"))
    with patch("agenttel_server.agents.error_budget.agent.get_provider_for_scope", return_value=mock_llm):
        analysis = await agent.reason(obs)

    assert "incident_correlations" in analysis
    assert isinstance(analysis["incident_correlations"], list)


async def test_reason_empty_without_deploy_data():
    """reason() returns empty deploy_correlations when no deploy data exists."""
    await _seed_for_eb()
    agent = ErrorBudgetAgent()

    obs = await agent.observe()
    assert obs.get("deploy_events") == []

    mock_llm = AsyncMock()
    mock_llm.analyze = AsyncMock(side_effect=Exception("LLM unavailable"))
    with patch("agenttel_server.agents.error_budget.agent.get_provider_for_scope", return_value=mock_llm):
        analysis = await agent.reason(obs)

    assert analysis.get("deploy_correlations") == []
    assert analysis.get("incident_correlations") == []


async def test_decide_generates_deploy_correlated_warning():
    """decide() generates budget_warning action when deploy is flagged as likely cause."""
    await _seed_for_eb(error_rate=0.08)
    agent = ErrorBudgetAgent()

    # Build analysis dict with deploy correlation showing likely cause
    analysis = {
        "service_assessments": [
            {
                "service": "payment-service",
                "zone": "orange",
                "avg_budget_remaining": 0.15,
                "min_budget_remaining": 0.12,
                "avg_burn_rate": 1.5,
                "max_burn_rate": 2.0,
                "needs_freeze": False,
                "can_lift_freeze": False,
                "deployment_recommendation": "Bug fixes only",
                "reasoning": "Budget in orange zone",
            },
        ],
        "reallocation_recommendations": [],
        "active_freezes": [],
        "forecasts": {},
        "trends": {},
        "deploy_correlations": [
            {
                "deploy_service": "payment-service",
                "deploy_version": "2.3.1",
                "deployed_at": datetime.now(timezone.utc).isoformat(),
                "burn_rate_before": 0.5,
                "burn_rate_after": 2.0,
                "burn_rate_change": 1.5,
                "is_likely_cause": True,
                "correlation_confidence": 0.85,
            },
        ],
        "incident_correlations": [],
        "overall_summary": "1 service in orange",
    }

    actions = await agent.decide(analysis)

    # Should have at least one budget_warning related to deploy correlation
    deploy_warnings = [
        a for a in actions
        if a.action_type == "budget_warning"
        and "deploy_correlation" in (a.params or {})
    ]
    assert len(deploy_warnings) >= 1
    warning = deploy_warnings[0]
    assert "v2.3.1" in warning.description
    assert warning.params["severity"] == "high"


async def test_decide_no_deploy_warning_without_likely_cause():
    """decide() does NOT generate deploy warning when no deploy is flagged."""
    await _seed_for_eb()
    agent = ErrorBudgetAgent()

    analysis = {
        "service_assessments": [
            {
                "service": "payment-service",
                "zone": "green",
                "avg_budget_remaining": 0.75,
                "min_budget_remaining": 0.70,
                "avg_burn_rate": 0.5,
                "max_burn_rate": 0.6,
                "needs_freeze": False,
                "can_lift_freeze": False,
                "deployment_recommendation": "Deploy freely",
                "reasoning": "Healthy budget",
            },
        ],
        "reallocation_recommendations": [],
        "active_freezes": [],
        "forecasts": {},
        "trends": {},
        "deploy_correlations": [
            {
                "deploy_service": "payment-service",
                "deploy_version": "2.3.0",
                "burn_rate_before": 0.5,
                "burn_rate_after": 0.6,
                "burn_rate_change": 0.1,
                "is_likely_cause": False,
                "correlation_confidence": 0.2,
            },
        ],
        "incident_correlations": [],
        "overall_summary": "All green",
    }

    actions = await agent.decide(analysis)

    deploy_warnings = [
        a for a in actions
        if a.action_type == "budget_warning"
        and "deploy_correlation" in (a.params or {})
    ]
    assert len(deploy_warnings) == 0
