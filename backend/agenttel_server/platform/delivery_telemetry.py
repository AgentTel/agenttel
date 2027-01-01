"""What a channel send leaves behind for whoever runs AgentTel: a CLIENT span per request, and counters per channel type.

    a dispatcher's request ──▶ CLIENT span "POST" (client_span)
        http.request.method, server.address, server.port, notification.channel.type,
        notification.event.action (an alert event's), http.request.resend_count (a retry's, from 1),
        http.response.status_code; on failure error.type (the status code, or the problem: timeout, unreachable, ...)
    a send's last try (BaseDispatcher._with_retry) ──▶ agenttel_channel_sends_total{channel_type, outcome}
                                                     agenttel_channel_last_success_timestamp_seconds{channel_type}

Never in a span or a label: the URL's path or query (a Slack webhook's path is its secret), a routing key or any
other secret, a tenant, a recipient or a message. The spans go through the OpenTelemetry API: they are recorded
once the process has an SDK tracer provider, and cost nothing until then.
"""

from __future__ import annotations

import contextvars
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

from opentelemetry import trace
from opentelemetry.trace import Span, SpanKind, Status, StatusCode

from agenttel_server.platform import prometheus

if TYPE_CHECKING:
    from agenttel_server.platform.dispatchers.base import DeliveryOutcome

# The instrumentation scope: this module, as a library names its tracer. Its attributes stay out of agenttel.*, which
# is the SDK registry's (tests/test_attribute_registry_guard.py): they describe the server's own sends, not an app.
TRACER_NAME = __name__
DELIVERED = "delivered"

# Which try of a send is running: 0 for the first, 1 for the first retry. Set by the retry loop, read by the span.
_resend: contextvars.ContextVar[int] = contextvars.ContextVar("agenttel_delivery_resend", default=0)


def _tracer() -> trace.Tracer:
    """The tracer the spans come from: the process's own provider's (a test points this at one of its own)."""
    return trace.get_tracer(TRACER_NAME)


@contextmanager
def resend(count: int) -> Iterator[None]:
    """Marks the requests made inside as the ``count``-th retry of their send (0: the first try)."""
    token = _resend.set(count)
    try:
        yield
    finally:
        _resend.reset(token)


@contextmanager
def client_span(channel_type: str, url: str, *, method: str = "POST", event_action: str | None = None) -> Iterator[Span]:
    """A CLIENT span around one request to ``url``: its host and port only, never its path or query. The caller
    ends it with ``answered`` or ``failed``."""
    parts = urlsplit(url)
    attributes: dict[str, str | int] = {
        "http.request.method": method,
        "server.address": parts.hostname or "",
        "server.port": parts.port or (443 if parts.scheme == "https" else 80),
        "notification.channel.type": channel_type,
    }
    if event_action:
        attributes["notification.event.action"] = event_action
    if _resend.get():
        attributes["http.request.resend_count"] = _resend.get()
    with _tracer().start_as_current_span(
        method, kind=SpanKind.CLIENT, attributes=attributes, record_exception=False, set_status_on_exception=False,
    ) as span:
        yield span


def answered(span: Span, status_code: int) -> None:
    """The response's status on its span; a 4xx or 5xx is an error, its code the error.type."""
    span.set_attribute("http.response.status_code", status_code)
    if status_code >= 400:
        failed(span, str(status_code))


def failed(span: Span, error_type: str) -> None:
    """A request that failed: ``error_type`` is its status code, or what went wrong (timeout, unreachable, ...),
    never an exception's text, which can quote a header."""
    span.set_attribute("error.type", error_type)
    span.set_status(Status(StatusCode.ERROR))


def count_send(channel_type: str, outcome: DeliveryOutcome) -> None:
    """A send's end, after its retries: delivered, or the problem that stopped it. Delivered also sets the type's
    last success, so a dashboard can see a channel type that has stopped getting through."""
    label = DELIVERED if outcome.delivered else str(outcome.problem or "error")
    prometheus.CHANNEL_SENDS.labels(channel_type, label).inc()
    if outcome.delivered:
        prometheus.CHANNEL_LAST_SUCCESS.labels(channel_type).set(time.time())
