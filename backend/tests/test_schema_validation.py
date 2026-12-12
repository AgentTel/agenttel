"""Tests for schema validation integration across the agents.

Covers:
1. Each agent's reason() with mock LLM returning VALID JSON matching schema
2. Each agent's reason() with MALFORMED JSON -> heuristic fallback (no exception)
3. SLO agent handling bare list vs dict format, and an answer with no proposals in it
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, patch

import pytest

from agenttel_server.agents.error_budget.agent import ErrorBudgetAgent
from agenttel_server.agents.slo.agent import SloAgent
from agenttel_server.data.storage import storage
from agenttel_server.llm.base import LLMResponse
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import SloDefinition, SloType
from agenttel_server.platform.telemetry_store import telemetry_store
from tests.sli_traffic import write_history, write_traffic

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

async def _seed_service(
    name: str = "payment-service",
    tier: str = "critical",
    operations: list[tuple[str, dict[str, float]]] | None = None,
) -> None:
    """Seed a service with operations and metrics into storage."""
    svc = Service(
        name=name,
        tier=tier,
        first_seen=datetime.now(timezone.utc) - timedelta(days=30),  # steady: past warming up
        last_seen=datetime.now(timezone.utc),
    )
    await storage.save_service(svc)

    if operations is None:
        operations = [
            (
                "POST /api/payments",
                {
                    "error_rate": 0.002,
                    "baseline_error_rate": 0.002,
                    "latency_p99_ms": 180.0,
                    "baseline_latency_p99_ms": 180.0,
                    "throughput_rpm": 500.0,
                    "latency_p50_ms": 45.0,
                },
            ),
        ]

    for op_name, metrics in operations:
        op = Operation(
            name=op_name,
            service_name=name,
            last_seen=datetime.now(timezone.utc),
        )
        await storage.save_operation(op)
        await storage.record_metrics(name, op_name, metrics)
        # The spans SLO budgets are measured from (platform/slo).
        await write_history(telemetry_store, name, op_name)
        await write_traffic(
            telemetry_store, name, op_name, requests=10_000,
            errors=10_000 * float(metrics.get("error_rate", 0)),
            latency_ms=float(metrics.get("latency_p99_ms", 100.0)),
        )


def _make_llm_response(content: object) -> LLMResponse:
    return LLMResponse(
        content=json.dumps(content) if not isinstance(content, str) else content,
        model="mock-model",
        usage={"input_tokens": 10, "output_tokens": 20},
    )


# ---------------------------------------------------------------------------
# SLO Agent reason() with valid JSON matching SloReasonResponse schema
# ---------------------------------------------------------------------------


async def test_slo_reason_valid_schema():
    """SLO Agent reason() with valid LLM JSON -> proposals populated via schema."""
    await _seed_service()
    agent = SloAgent()
    obs = await agent.observe()

    llm_response = {
        "proposals": [
            {
                "service": "payment-service",
                "operation": "POST /api/payments",
                "type": "availability",
                "target": 0.995,  # within the operation's normal 99.8% (test_slo_proposal_baseline_bound.py)
                "baseline": 0.998,
                "headroom_pct": 10.0,
                "reasoning": "High traffic critical service",
                "confidence": 0.9,
            },
        ],
    }

    mock_llm = AsyncMock()
    mock_llm.analyze = AsyncMock(return_value=_make_llm_response(llm_response))

    with patch("agenttel_server.agents.slo.agent.get_provider_for_scope", return_value=mock_llm):
        analysis = await agent.reason(obs)

    assert "proposals" in analysis
    proposals = analysis["proposals"]
    assert len(proposals) == 1
    assert proposals[0]["service"] == "payment-service"
    assert proposals[0]["target"] == 0.995
    assert proposals[0]["confidence"] == 0.9


# ---------------------------------------------------------------------------
# SLO Agent reason() with malformed JSON -> heuristic fallback
# ---------------------------------------------------------------------------


async def test_slo_reason_malformed_json_falls_back():
    """SLO Agent reason() with garbage LLM output -> heuristic proposals, no crash."""
    await _seed_service()
    agent = SloAgent()
    obs = await agent.observe()

    mock_llm = AsyncMock()
    mock_llm.analyze = AsyncMock(return_value=_make_llm_response("not valid json {{{"))

    with patch("agenttel_server.agents.slo.agent.get_provider_for_scope", return_value=mock_llm):
        analysis = await agent.reason(obs)

    # Heuristic fallback should still produce proposals
    assert "proposals" in analysis
    proposals = analysis["proposals"]
    assert len(proposals) >= 1
    types = {p["type"] for p in proposals}
    assert "availability" in types or "latency" in types


# ---------------------------------------------------------------------------
# Error Budget Agent reason() with valid JSON
# ---------------------------------------------------------------------------


async def test_error_budget_reason_valid_schema():
    """Error Budget Agent reason() with valid LLM JSON -> service assessments."""
    import uuid
    await _seed_service()
    # slos.id is a global PRIMARY KEY (no tenant prefix in PK) and ON
    # CONFLICT(id) does not refresh tenant_id, so reusing a literal id like
    # "slo-eb-1" across tests would leave the row pinned to the first
    # test's tenant — making this test's observe() return empty.
    slo = SloDefinition(
        id=f"slo-eb-1-{uuid.uuid4().hex[:8]}",
        name="payment-avail",
        service_name="payment-service",
        operation_name="POST /api/payments",
        slo_type=SloType.AVAILABILITY,
        target=0.999,
        window_days=30,
        created_at=datetime.now(timezone.utc) - timedelta(days=1),
    )
    await storage.save_slo(slo)

    agent = ErrorBudgetAgent()
    obs = await agent.observe()

    llm_response = {
        "service_assessments": [
            {
                "service": "payment-service",
                "zone": "green",
                "avg_budget_remaining": 0.93,
                "min_budget_remaining": 0.93,
                "avg_burn_rate": 2.0,
                "max_burn_rate": 2.0,
                "needs_freeze": False,
                "can_lift_freeze": False,
                "deployment_recommendation": "Deploy normally",
                "reasoning": "Budget healthy, burn rate elevated but within window",
            },
        ],
        "reallocation_recommendations": [],
        "overall_summary": "1 service analyzed: 1 green",
    }

    mock_llm = AsyncMock()
    mock_llm.analyze = AsyncMock(return_value=_make_llm_response(llm_response))

    with patch("agenttel_server.agents.error_budget.agent.get_provider_for_scope", return_value=mock_llm):
        analysis = await agent.reason(obs)

    assert "service_assessments" in analysis
    assessments = analysis["service_assessments"]
    assert len(assessments) == 1
    assert assessments[0]["service"] == "payment-service"
    # The budgets decide, whatever the valid answer said: green at 93%, and no freeze.
    [summary] = obs["service_summaries"]
    assert assessments[0]["zone"] == summary["zone"] != "green"
    assert assessments[0]["min_budget_remaining"] == summary["min_budget_remaining"] != 0.93
    assert assessments[0]["needs_freeze"] is (summary["zone"] == "red")
    assert assessments[0]["deployment_recommendation"] != "Deploy normally"


# ---------------------------------------------------------------------------
# Error Budget Agent reason() with malformed JSON -> heuristic fallback
# ---------------------------------------------------------------------------


async def test_error_budget_reason_malformed_json_falls_back():
    """Error Budget Agent reason() with garbage LLM output -> heuristic fallback."""
    await _seed_service()
    slo = SloDefinition(
        id="slo-eb-2",
        name="payment-avail-2",
        service_name="payment-service",
        operation_name="POST /api/payments",
        slo_type=SloType.AVAILABILITY,
        target=0.999,
        window_days=30,
        created_at=datetime.now(timezone.utc) - timedelta(days=1),
    )
    await storage.save_slo(slo)

    agent = ErrorBudgetAgent()
    obs = await agent.observe()

    mock_llm = AsyncMock()
    mock_llm.analyze = AsyncMock(return_value=_make_llm_response("{bad json!"))

    with patch("agenttel_server.agents.error_budget.agent.get_provider_for_scope", return_value=mock_llm):
        analysis = await agent.reason(obs)

    assert "service_assessments" in analysis
    assert isinstance(analysis["service_assessments"], list)
    assert len(analysis["service_assessments"]) >= 1


# ---------------------------------------------------------------------------
# SLO Agent handling bare list vs dict format from LLM
# ---------------------------------------------------------------------------


async def test_slo_reason_bare_list_format(caplog):
    """SLO Agent handles LLM returning a bare JSON array (not wrapped in dict): the prompt asks for one."""
    await _seed_service()
    agent = SloAgent()
    obs = await agent.observe()

    # LLM returns a bare list instead of {"proposals": [...]}
    bare_list = [
        {
            "service": "payment-service",
            "operation": "POST /api/payments",
            "type": "latency",
            "target": 190.0,  # within twice the normal p99: an LLM's target stops there
            "baseline": 180.0,
            "headroom_pct": 5.5,
            "reasoning": "Latency SLO based on P99",
            "confidence": 0.85,
        },
    ]

    mock_llm = AsyncMock()
    mock_llm.analyze = AsyncMock(return_value=_make_llm_response(bare_list))

    with patch("agenttel_server.agents.slo.agent.get_provider_for_scope", return_value=mock_llm):
        caplog.set_level(logging.WARNING, logger="agenttel_server.agents.llm_helpers")
        analysis = await agent.reason(obs)

    # parse_and_validate reads the array as the proposals, at the first try: nothing says it failed
    assert not [r for r in caplog.records if r.name == "agenttel_server.agents.llm_helpers"]
    assert "proposals" in analysis
    proposals = analysis["proposals"]
    assert len(proposals) == 1
    assert proposals[0]["type"] == "latency"
    assert proposals[0]["target"] == 190.0
    assert proposals[0]["confidence"] == 0.85


async def test_slo_reason_dict_format():
    """SLO Agent handles LLM returning a dict with 'proposals' key."""
    await _seed_service()
    agent = SloAgent()
    obs = await agent.observe()

    # LLM returns the standard dict format
    dict_format = {
        "proposals": [
            {
                "service": "payment-service",
                "operation": "POST /api/payments",
                "type": "availability",
                "target": 0.995,  # under the 99.6% that leaves half the budget at the normal 0.2% (test_slo_proposal_baseline_bound.py)
                "baseline": 0.998,
                "headroom_pct": 5.0,
                "reasoning": "Tight availability SLO",
                "confidence": 0.92,
            },
        ],
    }

    mock_llm = AsyncMock()
    mock_llm.analyze = AsyncMock(return_value=_make_llm_response(dict_format))

    with patch("agenttel_server.agents.slo.agent.get_provider_for_scope", return_value=mock_llm):
        analysis = await agent.reason(obs)

    assert "proposals" in analysis
    proposals = analysis["proposals"]
    assert len(proposals) == 1
    assert proposals[0]["type"] == "availability"
    assert proposals[0]["target"] == 0.995
    assert proposals[0]["confidence"] == 0.92


_NOT_READ = "Only where the schema doesn't read it."
_ONE_PROPOSAL = {
    "service": "payment-service", "operation": "POST /api/payments", "type": "availability", "target": 0.999,
    "baseline": 0.998, "headroom_pct": 10.0, "reasoning": _NOT_READ, "confidence": 0.9,
}


@pytest.mark.parametrize("answer", [
    {"result": [_ONE_PROPOSAL]},
    _ONE_PROPOSAL,
], ids=["object under another key", "one proposal, not in a list"])
async def test_slo_reason_answer_without_proposals_falls_back_to_heuristics(answer, caplog):
    """Neither has proposals where the schema reads them. Each once read as the model proposing nothing;
    now it fails validation, says so, and the heuristics propose."""
    await _seed_service()
    agent = SloAgent()
    obs = await agent.observe()

    mock_llm = AsyncMock()
    mock_llm.analyze = AsyncMock(return_value=_make_llm_response(answer))

    with patch("agenttel_server.agents.slo.agent.get_provider_for_scope", return_value=mock_llm):
        caplog.set_level(logging.WARNING, logger="agenttel_server.agents.llm_helpers")
        analysis = await agent.reason(obs)

    assert "validation failed for SloReasonResponse" in caplog.text
    proposals = analysis["proposals"]
    assert proposals, "the heuristics propose"
    assert not [p for p in proposals if p.get("reasoning") == _NOT_READ]
