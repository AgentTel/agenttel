"""Alert events: what a channel that opens and closes alerts takes, in place of a message.

A message channel (Slack, email, a webhook) gets one notice per alert, its title and body. An
alert-event channel (PagerDuty) keeps an alert open on its side until it is told the alert ended,
so it gets one event per alert it can open: a trigger when the alert fires, and a resolve, with the
same ``dedup_key``, when it ends. An ``Alert`` carries them as its ``page`` (platform/notifications.py),
and such a channel gets nothing else: no request for approval, no notice, no message.

What any agent's page shares, so a second agent that pages uses the same:

    PAGED_EVENT_TYPES, pages() ── which alerts reach a channel that pages: today burn-rate alerts (slo_alert) only
    page_summary() ───────────── the text an alert event leads with: "<title>: <what's measured>", cut to the limit
    sent_dedup_key() ─────────── the key as it leaves: a hash, so nothing of a tenant is in it
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Literal

AlertAction = Literal["trigger", "resolve"]

# The longest summary an alert event carries.
SUMMARY_LIMIT = 1024

# The notification event types that reach a channel that pages (one whose dispatcher takes events): burn-rate alerts
# alone. Approval requests, a paused agent and every other notice never page.
PAGED_EVENT_TYPES: frozenset[str] = frozenset({"slo_alert"})


@dataclass(frozen=True)
class AlertEvent:
    """One alert opening or ending, for a channel that keeps alerts open.

    ``dedup_key`` names the alert on our side, as it is kept: a dispatcher is handed only its hash (``sent_dedup_key``).
    ``severity`` is the agent's (critical, high, medium). ``source`` and ``group`` are the service,
    ``component`` what on it (may be ""), ``link`` an app path (``/slos/<id>``), ``details`` a few
    figures, sent as JSON can carry them (``json_safe``).
    """

    action: AlertAction
    dedup_key: str
    severity: str
    summary: str
    source: str
    component: str = ""
    group: str = ""
    event_class: str = ""
    link: str = ""
    details: Mapping[str, object] = field(default_factory=dict)


def sent_dedup_key(key: str) -> str:
    """A ``dedup_key`` as it leaves: its SHA-256, always, the same for a trigger and its resolve. 64 characters,
    within PagerDuty's 255."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()


def pages(event_type: str, page: tuple[AlertEvent, ...]) -> bool:
    """Whether a channel that pages gets an alert of ``event_type`` carrying ``page``: a type that pages, with
    events to send."""
    return event_type in PAGED_EVENT_TYPES and bool(page)


def page_summary(title: str, body: str) -> str:
    """An alert event's summary: the alert's title, then its body ("<title>: <body>"), as the other channels show
    them, within the limit."""
    return cut_summary(f"{title}: {body}")


def cut_summary(text: str, limit: int = SUMMARY_LIMIT) -> str:
    """``text`` within ``limit`` characters: one cut short ends with "…"."""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def json_safe(value: object) -> object:
    """``value`` as JSON can carry it: a number that isn't finite is None, and anything that isn't text,
    a number, a flag, a list or a map is its text."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(key): json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    return str(value)
