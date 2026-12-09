"""The LLM status shown in Settings and the top bar: on, rules only, or paused and why.

Built from memory only (settings, the killswitch, the usage tracker): no
provider call, no network, no database query, so it is cheap to poll.
"""

from __future__ import annotations

import importlib

from agenttel_server.config import settings
from agenttel_server.models.llm_status import (
    FAILURE_LABELS,
    FAILURE_MESSAGES,
    LlmFailureReason,
    LlmMode,
    LlmStatus,
)
from agenttel_server.platform.llm.base import llm_configured
from agenttel_server.platform.llm.killswitch import get_killswitch
from agenttel_server.platform.llm.usage_tracker import last_llm_success_at

_PROVIDER_MODULES = {
    "anthropic": "agenttel_server.platform.llm.anthropic",
    "openai": "agenttel_server.platform.llm.openai",
    "gemini": "agenttel_server.platform.llm.gemini",
}


def effective_model(provider: str | None = None) -> str:
    """The model in use: the configured one, else the provider module's DEFAULT_MODEL."""
    if settings.llm_model:
        return settings.llm_model
    module_name = _PROVIDER_MODULES.get(provider or settings.llm_provider)
    if module_name is None:
        return ""
    try:
        return getattr(importlib.import_module(module_name), "DEFAULT_MODEL", "")
    except ImportError:  # the provider's SDK isn't installed
        return ""


def llm_status() -> LlmStatus:
    """Whether agents reason with the model right now and, when paused, why and until when.

    Reads the killswitch with ``status()``, which never consumes its cooldown probe.
    """
    common = {
        "last_call_at": last_llm_success_at(),
        "provider": settings.llm_provider,
        "model": effective_model(),
    }
    if not llm_configured():
        return LlmStatus(mode=LlmMode.RULES, **common)

    ks = get_killswitch()
    if not ks.status()["disabled"]:
        return LlmStatus(mode=LlmMode.ON, **common)

    try:
        reason = LlmFailureReason(ks.reason_code or LlmFailureReason.OTHER.value)
    except ValueError:
        reason = LlmFailureReason.OTHER
    return LlmStatus(
        mode=LlmMode.PAUSED,
        reason=reason,
        reason_label=FAILURE_LABELS[reason],
        message=FAILURE_MESSAGES[reason],
        first_failed_at=ks.first_failed_at or ks.last_try_at,
        last_try_at=ks.last_try_at,
        next_try_at=ks.next_try_at,
        **common,
    )
