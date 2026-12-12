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
- The model's own words (reasoning, recommendations, summaries) are ``ModelWords``:
  stored and shown to the person who decides, so no link or image in them keeps a
  URL (``without_links``). A model steered by text in the telemetry can write one.
"""

from __future__ import annotations

import re
from typing import Annotated, ClassVar

from pydantic import AfterValidator, BaseModel, Field, NonNegativeInt

# ---------------------------------------------------------------------------
# The model's words: links keep their text, images their alt text, no URL stays
# ---------------------------------------------------------------------------

# A link's or image's destination: anything up to its closing parenthesis, with one level of
# parentheses inside it ("https://host/a_(b)"), and its title.
_DESTINATION = r"\((?:[^()]|\([^()]*\))*\)"
# [text](url), [text][ref]; with a "!" before it, an image: ![alt](url), ![alt][ref]. The text has no
# brackets of its own, so an image inside a link goes first: [![alt](img)](url) -> [alt](url) -> alt.
_LINK = re.compile(r"!?\[([^\[\]]*)\](?:" + _DESTINATION + r"|\[[^\[\]]*\])")
# A reference definition, "[ref]: url ...", on a line of its own.
_DEFINITION = re.compile(r"^ {0,3}\[[^\]\n]+\]:[ \t]*\S.*(?:\n|$)", re.MULTILINE)
# <scheme:...>, a link in Markdown (and in Slack), and the space before it.
_AUTOLINK = re.compile(r" ?<[A-Za-z][A-Za-z0-9+.\-]{1,31}:[^<>\s]*>")
# A bare URL, which GitHub-flavoured Markdown shows as a link, and the space before it.
_BARE_URL = re.compile(r" ?(?<![\w.])(?:https?://|www\.)[^\s<>]*", re.IGNORECASE)
_TRAILING = ".,:;!?'\")]*_~"  # punctuation after a URL is the sentence's, not the URL's


def _keep_trailing(match: re.Match[str]) -> str:
    url = match.group(0)
    return url[len(url.rstrip(_TRAILING)):]


def without_links(text: str) -> str:
    """The model's words with no URL a person could follow or a page could load: a link keeps its
    text, an image its alt text, and a reference definition, an autolink or a bare URL goes. Words
    without any of them are returned as they came."""
    plain = text
    while True:
        once = _LINK.sub(r"\1", plain)
        if once == plain:
            break
        plain = once
    plain = _BARE_URL.sub(_keep_trailing, _AUTOLINK.sub("", _DEFINITION.sub("", plain)))
    return plain if plain == text else plain.strip()


ModelWords = Annotated[str, AfterValidator(without_links)]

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
    reasoning: ModelWords = ""
    industry_comparison: ModelWords = ""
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
    deployment_recommendation: ModelWords = ""
    reasoning: ModelWords = ""


class ErrorBudgetReallocation(BaseModel):
    """A budget reallocation recommendation."""

    from_service: str = ""
    to_service: str = ""
    reasoning: ModelWords = ""


class ErrorBudgetReasonResponse(BaseModel):
    """Top-level response from the Error Budget Agent reason() LLM call."""

    service_assessments: list[ErrorBudgetServiceAssessment] = Field(default_factory=list)
    reallocation_recommendations: list[ErrorBudgetReallocation] = Field(default_factory=list)
    overall_summary: ModelWords = ""


# ---------------------------------------------------------------------------
# Custom agents — reason() LLM response
# ---------------------------------------------------------------------------

class CustomAgentAnalysis(BaseModel):
    """What a custom agent's LLM call returns (agents/custom/agent.py). Its recommendation goes into
    the action's description, and all of it into the action's params: only these keys are kept."""

    analysis: ModelWords = ""
    root_cause: ModelWords = ""
    recommendation: ModelWords = ""
    confidence: float | None = None
