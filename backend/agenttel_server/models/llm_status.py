"""LLM status: whether agents reason with the model, and if not, why (GET /api/settings/llm).

The frontend's ``LlmStatus`` type mirrors ``LlmStatus`` here.
"""

from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import BaseModel


class LlmMode(str, Enum):
    """How the agents reason right now."""

    RULES = "rules"  # no API key: agents run on rules only
    ON = "on"  # the model is in use
    PAUSED = "paused"  # the provider failed; calls are paused until the next try


class LlmFailureReason(str, Enum):
    """Why the provider failed, classified from the error it raised."""

    INVALID_KEY = "invalid_key"
    QUOTA = "quota"
    RATE_LIMITED = "rate_limited"
    UNREACHABLE = "unreachable"
    TIMEOUT = "timeout"
    OTHER = "other"


# One plain sentence per reason. These are what the API and the UI show; the
# provider's own error text goes only to the server log.
FAILURE_MESSAGES: dict[LlmFailureReason, str] = {
    LlmFailureReason.INVALID_KEY: "The provider rejected the API key",
    LlmFailureReason.QUOTA: "The provider's quota or billing limit was reached",
    LlmFailureReason.RATE_LIMITED: "Too many requests: the provider is rate limiting",
    LlmFailureReason.UNREACHABLE: "Couldn't reach the provider",
    LlmFailureReason.TIMEOUT: "The provider didn't answer in time",
    LlmFailureReason.OTHER: "The provider returned an error",
}

# Each reason's short label: Settings → LLM names a pause's reason by it (status.reason_label), and the
# chat says it after a failed call ("The LLM didn't answer: Timed out."). Both read it from here.
FAILURE_LABELS: dict[LlmFailureReason, str] = {
    LlmFailureReason.INVALID_KEY: "Invalid key",
    LlmFailureReason.QUOTA: "Out of quota",
    LlmFailureReason.RATE_LIMITED: "Rate limited",
    LlmFailureReason.UNREACHABLE: "Couldn’t reach the provider",
    LlmFailureReason.TIMEOUT: "Timed out",
    LlmFailureReason.OTHER: "Another error",
}


class LlmStatus(BaseModel):
    """The ``status`` object of GET /api/settings/llm. Built from memory, no provider call."""

    mode: LlmMode
    reason: LlmFailureReason | None = None  # set only when paused
    reason_label: str | None = None  # the reason's label (FAILURE_LABELS); set only when paused
    message: str | None = None  # the reason as one plain sentence; set only when paused
    first_failed_at: datetime | None = None  # when this outage started; null unless paused
    last_try_at: datetime | None = None  # the last failed try; null unless paused
    next_try_at: datetime | None = None  # when the pause ends and one call is tried again
    last_call_at: datetime | None = None  # the last successful call (since this server started)
    provider: str
    model: str
