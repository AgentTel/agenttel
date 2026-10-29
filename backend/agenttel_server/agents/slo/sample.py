"""How much data an operation needs before the SLO agent proposes an SLO for it.

    baseline? ──yes──▶ propose as usual (a server median-of-hourly baseline needs
       │                24 hours of data; an SDK baseline counts as history too)
       no
       │
    spans in the window ≥ MIN_PROPOSAL_SPANS? ──no──▶ no proposal yet
       │
      yes
       ▼
    propose; under 24 hours of data it is provisional: the proposal's
    ``provisional`` flag is set and confidence ≤ PROVISIONAL_MAX_CONFIDENCE

Provisional is a field, not a sentence in the reasoning: the agent re-checks
pending proposals daily and clears it once a day of data is in, so the
reasoning keeps only the evidence (``strip_provisional``).

"The window" is the streaming aggregator's: the server counts spans over its last
AGGREGATE_WINDOW_BUCKETS minutes (``computed_span_count``). Until its first count
arrives (under a minute after the first spans) the sample is 0: throughput
estimated from a few seconds of arrivals would let a proposal through on almost
no data. Only with streaming error rates off, so that no count ever comes, does
throughput × the same window stand in for it.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

from agenttel_server.config import settings
from agenttel_server.platform.telemetry.sketch_aggregator import AGGREGATE_WINDOW_BUCKETS

MIN_PROPOSAL_SPANS = 50
PROVISIONAL_MAX_CONFIDENCE = 0.6
PROVISIONAL_HOURS = 24.0  # under this much data a proposal is provisional


def span_sample(entry: Mapping[str, object]) -> float:
    """Spans behind the operation's current numbers."""
    count = entry.get("computed_span_count")
    if count is not None:
        return float(count)  # type: ignore[arg-type]
    if settings.slo_streaming_error_rate_enabled:
        return 0.0  # the server's first count is on its way
    return float(entry.get("throughput_rpm", 0) or 0) * AGGREGATE_WINDOW_BUCKETS  # type: ignore[arg-type]


def has_history(entry: Mapping[str, object]) -> bool:
    """True when a baseline exists (server-computed or from the AgentTel SDK)."""
    return entry.get("baseline_error_rate") is not None or entry.get("baseline_latency_p99_ms") is not None


def ready_for_proposal(entry: Mapping[str, object]) -> bool:
    return has_history(entry) or span_sample(entry) >= MIN_PROPOSAL_SPANS


def is_provisional(entry: Mapping[str, object], data_hours: float) -> bool:
    """Under a day of data, and no baseline (server or SDK) to anchor the target on.

    An SDK baseline is history the server's store doesn't hold, so a target
    anchored on it isn't resting on a short sample (its risk still says how
    little of the store's own data backs it).
    """
    return data_hours < PROVISIONAL_HOURS and not has_history(entry)


# Sentences end at . ! or ? followed by space (not at the point in "99.5").
_SENTENCE_BREAK = re.compile(r"(?<=[.!?])(\s+)")
_PROVISIONAL = re.compile(r"provisional|after a day of traffic|under 24 hours of data", re.IGNORECASE)


def strip_provisional(reasoning: str) -> str:
    """The reasoning without sentences saying the target is provisional: the
    ``provisional`` field says that, and only while it is true."""
    parts = _SENTENCE_BREAK.split(reasoning.strip())
    kept: list[str] = []
    for i in range(0, len(parts), 2):  # sentence, then the space after it
        sentence = parts[i]
        if sentence and not _PROVISIONAL.search(sentence):
            kept.extend([sentence, parts[i + 1] if i + 1 < len(parts) else ""])
    return "".join(kept).strip()


def cap_provisional(
    proposals: list[dict[str, object]], provisional: set[tuple[str, str]],
) -> list[dict[str, object]]:
    """Cap confidence for provisional operations; keep the note out of every reasoning.

    Applied to every proposal, whether the LLM or the heuristics wrote it, so the
    rule holds even when a model ignores the prompt.
    """
    capped: list[dict[str, object]] = []
    for proposal in proposals:
        updated = {**proposal, "reasoning": strip_provisional(str(proposal.get("reasoning", "")))}
        if (proposal.get("service"), proposal.get("operation")) in provisional:
            confidence = float(proposal.get("confidence", PROVISIONAL_MAX_CONFIDENCE))  # type: ignore[arg-type]
            updated["confidence"] = min(confidence, PROVISIONAL_MAX_CONFIDENCE)
        capped.append(updated)
    return capped
