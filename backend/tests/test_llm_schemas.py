"""Tests for LLM output schema validation and parse helpers.

Covers:
- Each schema validates correct input
- Schemas reject out-of-range values
- parse_and_validate with valid JSON
- parse_and_validate with invalid JSON -> returns fallback
- parse_and_validate with markdown code fences
- parse_and_validate with valid JSON but invalid schema -> returns fallback
- parse_and_validate with a top-level array -> the field a schema names for one
  (only the SLO proposals); every other schema fails it
"""

from __future__ import annotations

import json
from typing import ClassVar

import pytest
from pydantic import BaseModel, ValidationError

from agenttel_server.agents import schemas
from agenttel_server.agents.llm_helpers import parse_and_validate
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

    def test_slo_reason_response_needs_its_proposals(self):
        """An answer without them isn't one: the agent falls back to its heuristics."""
        with pytest.raises(ValidationError):
            SloReasonResponse()
        assert SloReasonResponse(proposals=[]).proposals == []

    def test_slo_decide_response(self):
        d = SloDecideResponse(submit_proposals=[0, 2, 3])
        assert d.submit_proposals == [0, 2, 3]

    def test_slo_decide_response_needs_its_indexes(self):
        """An answer without them isn't one: the agent submits every proposal, and keeps no answer
        that would turn them all down."""
        with pytest.raises(ValidationError):
            SloDecideResponse()
        assert SloDecideResponse(submit_proposals=[]).submit_proposals == []

    def test_slo_decide_response_rejects_a_negative_index(self):
        """One would count from the end, and submit a proposal twice."""
        with pytest.raises(ValidationError):
            SloDecideResponse(submit_proposals=[-1, 2])

    def test_slo_proposal_rejects_bad_confidence(self):
        with pytest.raises(ValidationError):
            SloProposal(service="svc", operation="op", confidence=1.5)

    def test_slo_proposal_rejects_negative_confidence(self):
        with pytest.raises(ValidationError):
            SloProposal(service="svc", operation="op", confidence=-0.1)








class TestErrorBudgetSchemas:
    def test_service_assessment_valid(self):
        a = ErrorBudgetServiceAssessment(
            service="api-gateway", needs_freeze=False, deployment_recommendation="Bug fixes only",
        )
        assert a.needs_freeze is False
        assert a.can_lift_freeze is None  # said nothing about it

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
# parse_and_validate: a top-level array, for the one schema that names a field for it
# ---------------------------------------------------------------------------

_PROPOSAL = {"service": "auth-service", "operation": "POST /api/login", "type": "latency", "target": 135.0}


def _answer_schemas() -> list[type[BaseModel]]:
    return [
        obj for obj in vars(schemas).values()
        if isinstance(obj, type) and issubclass(obj, BaseModel) and obj.__module__ == schemas.__name__
    ]


class TestTopLevelArray:
    """The SLO prompt asks for an array of proposals, and models answer either way. Only a schema whose
    prompt asks for an array names a field for one (``array_field``); every other schema wants the
    object its prompt asks for, and an array fails it, as before."""

    @pytest.mark.parametrize("raw", [
        json.dumps([_PROPOSAL]),
        f"```json\n{json.dumps([_PROPOSAL])}\n```",
        json.dumps({"proposals": [_PROPOSAL]}),
    ], ids=["array", "fenced array", "object"])
    def test_an_array_reads_as_the_object_does(self, raw, caplog):
        result = parse_and_validate(raw, SloReasonResponse)
        assert result == SloReasonResponse(proposals=[SloProposal(**_PROPOSAL)])
        assert not caplog.records, "nothing failed, so nothing says it did"

    def test_an_empty_array_is_no_proposals(self):
        assert parse_and_validate("[]", SloReasonResponse) == SloReasonResponse(proposals=[])

    def test_only_the_slo_proposals_name_a_field_for_an_array(self):
        named = {s.__name__: getattr(s, "array_field", None) for s in _answer_schemas()}
        assert {name: field for name, field in named.items() if field is not None} == {"SloReasonResponse": "proposals"}
        assert "array_field" not in SloReasonResponse.model_fields, "a ClassVar, not a field the model answers"

    @pytest.mark.parametrize("raw", ["[]", "[0]", "[0, 2]"])
    def test_the_submit_decision_doesnt_read_an_array(self, raw, caplog):
        """Its prompt asks for an object, so an array fails, and the agent submits every proposal."""
        assert parse_and_validate(raw, SloDecideResponse) is None
        assert "validation failed for SloDecideResponse" in caplog.text

    def test_one_list_field_alone_doesnt_read_an_array(self, caplog):
        class Answer(BaseModel):
            actions: list[int] = []
            summary: str = ""

        assert parse_and_validate("[1]", Answer) is None
        assert "validation failed for Answer" in caplog.text

    def test_the_other_fields_take_their_defaults(self):
        class Answer(BaseModel):
            array_field: ClassVar[str] = "actions"
            actions: list[int] = []
            summary: str = ""

        assert parse_and_validate("[1]", Answer) == Answer(actions=[1], summary="")

    def test_a_schema_with_two_list_fields_doesnt_read_an_array_as_either(self, caplog):
        fallback = ErrorBudgetReasonResponse(overall_summary="fallback")
        assert parse_and_validate('[{"service": "svc"}]', ErrorBudgetReasonResponse, fallback=fallback) is fallback
        assert "validation failed for ErrorBudgetReasonResponse" in caplog.text

    def test_a_schema_with_no_list_field_doesnt_read_an_array(self):
        assert parse_and_validate(json.dumps([_PROPOSAL]), SloProposal) is None

    def test_an_array_whose_items_dont_validate_is_still_a_failure(self, caplog):
        assert parse_and_validate('[{"service": "svc"}]', SloReasonResponse) is None
        assert "validation failed for SloReasonResponse" in caplog.text

    def test_an_array_with_a_required_field_left_out_is_still_a_failure(self):
        class Answer(BaseModel):
            array_field: ClassVar[str] = "actions"
            actions: list[int]
            summary: str

        assert parse_and_validate("[1]", Answer) is None


class TestAnswersTheSloAgentCantUse:
    """Each fails validation and logs, so the agent falls back to its heuristics instead of reading it as
    proposing nothing, or as a proposal counted from the end."""

    @pytest.mark.parametrize("raw", [
        json.dumps({"result": [_PROPOSAL]}),
        json.dumps(_PROPOSAL),
        "{}",
    ], ids=["object under another key", "one proposal, not in a list", "empty object"])
    def test_an_object_without_proposals(self, raw, caplog):
        assert parse_and_validate(raw, SloReasonResponse) is None
        assert "validation failed for SloReasonResponse" in caplog.text

    def test_an_object_with_no_proposals_is_an_answer(self, caplog):
        assert parse_and_validate('{"proposals": []}', SloReasonResponse) == SloReasonResponse(proposals=[])
        assert not caplog.records

    @pytest.mark.parametrize("raw", ['{"submit_proposals": [-1, 2]}', '{"submit_proposals": [-1]}'])
    def test_a_negative_index_to_submit(self, raw, caplog):
        assert parse_and_validate(raw, SloDecideResponse) is None
        assert "validation failed for SloDecideResponse" in caplog.text
