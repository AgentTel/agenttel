"""Tests for LLM output schema validation and parse helpers.

Covers:
- Each schema validates correct input
- Schemas reject out-of-range values
- parse_and_validate with valid JSON
- parse_and_validate with invalid JSON -> returns fallback
- parse_and_validate with markdown code fences
- parse_and_validate with valid JSON but invalid schema -> returns fallback
- validate_and_retry with successful first attempt
- validate_and_retry with retry on validation failure
- validate_and_retry when LLM call raises an exception
"""

from __future__ import annotations

from dataclasses import dataclass
from unittest.mock import AsyncMock

import pytest
from pydantic import ValidationError

from agenttel_server.agents.llm_helpers import parse_and_validate, validate_and_retry
from agenttel_server.agents.schemas import (
    ErrorBudgetReasonResponse,
    ErrorBudgetServiceAssessment,
    SloDecideResponse,
    SloProposal,
    SloReasonResponse,
)

# ---------------------------------------------------------------------------
# Schema validation tests — correct input
# ---------------------------------------------------------------------------


class TestSloSchemas:
    def test_slo_proposal_valid(self):
        p = SloProposal(service="api-gateway", operation="GET /users", type="availability",
                        target=0.999, baseline=0.9995, headroom_pct=10.0,
                        reasoning="Based on observed error rate", confidence=0.8)
        assert p.service == "api-gateway"
        assert p.target == 0.999
        assert p.confidence == 0.8

    def test_slo_proposal_defaults(self):
        p = SloProposal(service="svc", operation="op")
        assert p.type == "availability"
        assert p.target == 0.99
        assert p.confidence == 0.5

    def test_slo_reason_response_with_proposals(self):
        r = SloReasonResponse(proposals=[
            SloProposal(service="svc", operation="op", type="latency", target=200.0),
        ])
        assert len(r.proposals) == 1
        assert r.proposals[0].type == "latency"

    def test_slo_reason_response_empty(self):
        r = SloReasonResponse()
        assert r.proposals == []

    def test_slo_decide_response(self):
        d = SloDecideResponse(submit_proposals=[0, 2, 3])
        assert d.submit_proposals == [0, 2, 3]

    def test_slo_proposal_rejects_bad_confidence(self):
        with pytest.raises(ValidationError):
            SloProposal(service="svc", operation="op", confidence=1.5)

    def test_slo_proposal_rejects_negative_confidence(self):
        with pytest.raises(ValidationError):
            SloProposal(service="svc", operation="op", confidence=-0.1)








class TestErrorBudgetSchemas:
    def test_service_assessment_valid(self):
        a = ErrorBudgetServiceAssessment(
            service="api-gateway", zone="orange",
            avg_budget_remaining=0.20, min_budget_remaining=0.12,
            max_burn_rate=2.5, needs_freeze=False,
            deployment_recommendation="Bug fixes only",
        )
        assert a.zone == "orange"
        assert a.needs_freeze is False

    def test_error_budget_reason_response(self):
        r = ErrorBudgetReasonResponse(
            service_assessments=[
                ErrorBudgetServiceAssessment(service="svc1", zone="green"),
                ErrorBudgetServiceAssessment(service="svc2", zone="red", needs_freeze=True),
            ],
            overall_summary="2 services analyzed",
        )
        assert len(r.service_assessments) == 2
        assert r.overall_summary == "2 services analyzed"




# ---------------------------------------------------------------------------
# parse_and_validate tests
# ---------------------------------------------------------------------------


class TestParseAndValidate:



    def test_markdown_code_fences_json(self):
        raw = '```json\n{"proposals": [{"service": "svc", "operation": "op"}]}\n```'
        result = parse_and_validate(raw, SloReasonResponse)
        assert result is not None
        assert len(result.proposals) == 1
        assert result.proposals[0].service == "svc"

    def test_markdown_code_fences_no_closing(self):
        raw = '```json\n{"proposals": []}\nsome trailing text'
        result = parse_and_validate(raw, SloReasonResponse)
        # Without proper closing ```, the parser strips the first line and
        # tries to parse the rest, which is invalid JSON.
        # This should return None since "some trailing text" breaks JSON.
        assert result is None

    def test_valid_json_but_fails_schema_validation(self):
        # Valid JSON but confidence > 1 violates the schema constraint
        raw = '{"service": "svc", "operation": "op", "confidence": 5.0}'
        result = parse_and_validate(raw, SloProposal)
        assert result is None

    def test_valid_json_schema_failure_returns_fallback(self):
        raw = '{"service": "svc", "operation": "op", "confidence": 5.0}'
        fallback = SloProposal(service="default", operation="default")
        result = parse_and_validate(raw, SloProposal, fallback=fallback)
        assert result is fallback
        assert result.service == "default"





# ---------------------------------------------------------------------------
# validate_and_retry tests
# ---------------------------------------------------------------------------




@dataclass
class FakeLLMResponse:
    content: str


class TestValidateAndRetry:



    @pytest.mark.asyncio
    async def test_llm_exception_triggers_retry(self):
        llm = AsyncMock()
        llm.analyze.side_effect = [
            RuntimeError("API timeout"),
            FakeLLMResponse(content='{"proposals": []}'),
        ]
        result = await validate_and_retry(
            llm=llm, system_prompt="sys", data={}, question="q",
            schema=SloReasonResponse, max_retries=1,
        )
        assert result is not None
        assert result.proposals == []
        assert llm.analyze.call_count == 2

    @pytest.mark.asyncio
    async def test_no_retries_configured(self):
        llm = AsyncMock()
        llm.analyze.return_value = FakeLLMResponse(content="bad json")
        result = await validate_and_retry(
            llm=llm, system_prompt="sys", data={}, question="q",
            schema=SloReasonResponse, max_retries=0,
        )
        assert result is None
        assert llm.analyze.call_count == 1
