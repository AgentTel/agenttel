"""Prompt templates for the SLO Agent."""

from __future__ import annotations

# SLO Agent prompts are defined in the central prompt library.
# Re-export them here for consistency with other agent packages.
from app.llm.prompts import (
    SLO_ANALYSIS_SYSTEM as SLO_ANALYSIS_SYSTEM,
)
from app.llm.prompts import (
    SLO_BUDGET_ANALYSIS_PROMPT as SLO_BUDGET_ANALYSIS_PROMPT,
)
from app.llm.prompts import (
    SLO_DECISION_PROMPT as SLO_DECISION_PROMPT,
)

__all__ = [
    "SLO_ANALYSIS_SYSTEM",
    "SLO_BUDGET_ANALYSIS_PROMPT",
    "SLO_DECISION_PROMPT",
]
