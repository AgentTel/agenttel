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

from pydantic import BaseModel, Field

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

    The LLM may return either a bare list of proposals *or* a dict with
    a ``proposals`` key.  ``parse_and_validate`` is called after the caller
    normalises the list case into ``{"proposals": [...]}``.
    """

    proposals: list[SloProposal] = Field(default_factory=list)


class SloDecideResponse(BaseModel):
    """Response from the SLO Agent decide() LLM call.

    The LLM returns which proposal indexes to submit (auto-approve).
    """

    submit_proposals: list[int] = Field(default_factory=list)


# ---------------------------------------------------------------------------
# Error Budget Agent — reason() LLM response
# ---------------------------------------------------------------------------

class ErrorBudgetServiceAssessment(BaseModel):
    """Per-service budget assessment from the Error Budget Agent."""

    service: str
    zone: str = "green"
    avg_budget_remaining: float = 1.0
    min_budget_remaining: float = 1.0
    # None without requests in the last hour: no rate, not a rate of zero.
    avg_burn_rate: float | None = None
    max_burn_rate: float | None = None
    needs_freeze: bool = False
    can_lift_freeze: bool = False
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
