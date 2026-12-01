"""Pydantic schemas for validating LLM outputs from agent reason() methods.

Each schema corresponds to the JSON shape that an agent's LLM call is expected
to return.  These are used by ``llm_helpers.parse_and_validate`` to replace
ad-hoc ``json.loads()`` + manual field checking.

Design notes
------------
- Schemas are deliberately *lenient* (wide defaults, few required fields) so
  that partial or slightly-off LLM responses still parse into a usable object
  rather than raising a hard validation error.
- Fields use the exact names found in the actual agent code so the validated
  objects are drop-in replacements for the raw dicts that agents use today.
"""

from __future__ import annotations

from typing import ClassVar

from pydantic import BaseModel, Field, NonNegativeInt

# ---------------------------------------------------------------------------
# SLO Agent — reason() LLM response
# ---------------------------------------------------------------------------

class SloProposal(BaseModel):
    """A single SLO proposal from the LLM or heuristic analysis."""

    service: str
    operation: str
    type: str = "availability"  # "availability" or "latency"
    target: float = Field(default=0.99)
    baseline: float = 0.0
    headroom_pct: float = 0.0
    reasoning: str = ""
    industry_comparison: str = ""
    confidence: float = Field(default=0.5, ge=0, le=1)


class SloReasonResponse(BaseModel):
    """Top-level response from the SLO Agent reason() LLM call.

    The prompt asks for a JSON array of proposals, which ``parse_and_validate``
    reads as ``proposals`` (``array_field``); an object with a ``proposals`` key
    is read the same. ``proposals`` is required, unlike the lenient defaults
    elsewhere here: an object without it holds no answer, so it fails validation
    and the agent falls back to its heuristics rather than proposing nothing.
    """

    # The one schema whose prompt asks for an array: parse_and_validate reads one as this field.
    array_field: ClassVar[str] = "proposals"

    proposals: list[SloProposal]


class SloDecideResponse(BaseModel):
    """Response from the SLO Agent decide() LLM call.

    The LLM returns which proposal indexes to submit (auto-approve). An index is
    never negative: one that is fails validation, as any answer the agent can't
    read does. ``submit_proposals`` is required, as ``SloReasonResponse.proposals``
    is: an object without it holds no answer, so the agent submits every proposal
    and keeps no answer, where a default would read as turning them all down.
    """

    submit_proposals: list[NonNegativeInt]


# ---------------------------------------------------------------------------
# Error Budget Agent — reason() LLM response
# ---------------------------------------------------------------------------

class ErrorBudgetServiceAssessment(BaseModel):
    """What an LLM says about a service. The budgets decide (ErrorBudgetAgent.reason): an answer gives
    words. ``needs_freeze`` and ``can_lift_freeze`` are read only to see whether the words argue
    against what the budgets decided: None says nothing either way."""

    service: str
    needs_freeze: bool | None = None
    can_lift_freeze: bool | None = None
    deployment_recommendation: str = ""
    reasoning: str = ""


class ErrorBudgetReallocation(BaseModel):
    """A budget reallocation recommendation."""

    from_service: str = ""
    to_service: str = ""
    reasoning: str = ""


class ErrorBudgetReasonResponse(BaseModel):
    """Top-level response from the Error Budget Agent reason() LLM call."""

    service_assessments: list[ErrorBudgetServiceAssessment] = Field(default_factory=list)
    reallocation_recommendations: list[ErrorBudgetReallocation] = Field(default_factory=list)
    overall_summary: str = ""
