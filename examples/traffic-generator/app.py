"""Demo traffic for the AgentTel quickstart, sent with the plain OpenTelemetry SDK.

Three services, each with a few HTTP operations, at a steady rate with a small
error rate. Errors arrive both ways real apps report them: a span status of
ERROR, and an HTTP 5xx on a server span. Every 20 minutes, starting 15 minutes
in, POST /payments fails a quarter of its requests for 3 minutes, so error
budgets and burn rates have something to show.

Requests make calls, as real apps do, so the demo has multi-span traces and a
topology. A call to another service is a CLIENT span whose SERVER child
the callee's own tracer provider exports, as a separate app would; a call to
something that sends no spans is a CLIENT span named by its attributes:

    storefront ──▶ accounts            storefront ──▶ catalog (postgresql)
    checkout ───▶ accounts             checkout ───▶ payment-provider (external)
                                       checkout, accounts ──▶ postgresql, redis

    minute   0 ────────── 15 ── 18 ─────────────── 35 ── 38 ──── …
             steady       burst                    burst

A demo outage runs only when someone starts it by hand, with SIGUSR1: for 5
minutes every accounts GET /me request fails, and so does each storefront or
checkout request whose GET /me call failed. Outside it, a call's failure stays
with the call, so the callers' error rates are their own.

Configuration is the standard OTEL_* environment variables (endpoint, protocol,
compression) plus an AgentTel ingest key, read from AGENTTEL_INGEST_KEY_FILE
(the backend writes one for the quickstart) or AGENTTEL_INGEST_KEY.
"""

from __future__ import annotations

import logging
import os
import random
import signal
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from opentelemetry import trace
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor
from opentelemetry.trace import SpanKind, Status, StatusCode

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("traffic-generator")

TICK_SECONDS = 0.25
BURST_FIRST_MINUTE = 15
BURST_EVERY_MINUTES = 20
BURST_MINUTES = 3
BURST_ERROR_RATE = 0.25
OUTAGE_SECONDS = 5 * 60
OUTAGE_OPERATION = ("accounts", "GET /me")


@dataclass(frozen=True)
class Call:
    """A call a request makes: to another service's operation, or to a leaf that sends no spans."""

    name: str  # the CLIENT span's name; for a service, the callee's operation
    service: str | None = None  # a service in SERVICES, whose SERVER span is the child
    attributes: tuple[tuple[str, str], ...] = ()  # what names a leaf: db.*, peer.service, server.address
    error_rate: float = 0.001  # a leaf call's own failures


DB_CATALOG = Call("SELECT catalog", attributes=(("db.system", "postgresql"), ("db.namespace", "catalog")))
DB_ORDERS = Call("SELECT orders", attributes=(("db.system", "postgresql"), ("db.namespace", "orders")))
DB_USERS = Call("SELECT users", attributes=(("db.system", "postgresql"), ("db.namespace", "users")))
CACHE = Call("GET session", attributes=(("db.system", "redis"),))
PAYMENT_PROVIDER = Call("POST /v1/charges", attributes=(
    ("peer.service", "payment-provider"), ("server.address", "api.payments.example"),
), error_rate=0.002)


@dataclass
class Operation:
    method: str
    route: str
    per_second: float  # steady request rate
    median_ms: float  # latency is log-normal around this
    error_rate: float
    error_style: str  # "status": span status ERROR; "http": HTTP 5xx, status unset
    bursts: bool = False
    calls: tuple[Call, ...] = ()
    _due: float = 0.0  # fractional requests carried to the next tick

    @property
    def name(self) -> str:
        return f"{self.method} {self.route}"


SERVICES: dict[str, list[Operation]] = {
    "storefront": [
        Operation("GET", "/products", 3.0, 40, 0.002, "http", calls=(DB_CATALOG,)),
        Operation("GET", "/products/{id}", 2.0, 25, 0.001, "http", calls=(DB_CATALOG,)),
        Operation("POST", "/cart", 1.0, 60, 0.005, "status", calls=(Call("GET /me", "accounts"),)),
    ],
    "checkout": [
        Operation("POST", "/checkout", 0.8, 180, 0.005, "status",
                  calls=(Call("GET /me", "accounts"), DB_ORDERS)),
        Operation("POST", "/payments", 0.8, 250, 0.003, "http", bursts=True, calls=(PAYMENT_PROVIDER,)),
        Operation("GET", "/orders/{id}", 1.0, 35, 0.001, "http", calls=(DB_ORDERS,)),
    ],
    "accounts": [
        Operation("POST", "/login", 1.0, 90, 0.01, "http", calls=(DB_USERS, CACHE)),
        Operation("GET", "/me", 2.0, 15, 0.0005, "status", calls=(CACHE,)),
    ],
}
OPERATIONS = {(service, op.name): op for service, ops in SERVICES.items() for op in ops}


def read_ingest_key() -> str:
    """The ingest key, waiting up to a minute for the backend to write it."""
    if os.environ.get("AGENTTEL_INGEST_KEY"):
        return os.environ["AGENTTEL_INGEST_KEY"]
    path = Path(os.environ.get("AGENTTEL_INGEST_KEY_FILE", "/data/quickstart-ingest-key"))
    for _ in range(30):
        if path.is_file() and path.read_text().strip():
            return path.read_text().strip()
        time.sleep(2)
    sys.exit(f"No ingest key: {path} is missing. Is the AgentTel backend running?")


def in_burst(started: float, now: float) -> bool:
    minutes = (now - started) / 60
    if minutes < BURST_FIRST_MINUTE:
        return False
    return (minutes - BURST_FIRST_MINUTE) % BURST_EVERY_MINUTES < BURST_MINUTES


def start_outage(now: float) -> float:
    """When a demo outage started at ``now`` ends.

    Starting one while another runs restarts the 5 minutes.
    """
    return now + OUTAGE_SECONDS


def in_outage(until: float, now: float) -> bool:
    return now < until


def emit(tracers, service: str, op: Operation, burst: bool, outage: bool, *,
         parent=None, window=None) -> bool:
    """One server span for one request, with its calls; returns whether it failed.

    A request comes in now, or, as a callee, within its caller's CLIENT span (``window``).
    In a demo outage (``outage``), accounts GET /me fails, and so does a request whose GET /me
    call failed.
    """
    if window is None:
        duration_ms = random.lognormvariate(0, 0.5) * op.median_ms
        end_ns = time.time_ns()
        start_ns = end_ns - int(duration_ms * 1_000_000)
    else:
        start_ns, end_ns = window
    error_rate = BURST_ERROR_RATE if burst and op.bursts else op.error_rate
    failed = random.random() < error_rate
    if outage and (service, op.name) == OUTAGE_OPERATION:
        failed = True

    span = tracers[service].start_span(op.name, kind=SpanKind.SERVER, start_time=start_ns, context=parent)
    if make_calls(tracers, service, op, burst, outage, span, start_ns, end_ns) and outage:
        failed = True
    span.set_attribute("http.request.method", op.method)
    span.set_attribute("http.route", op.route)
    span.set_attribute("url.path", op.route.replace("{id}", str(random.randint(1, 5000))))
    if failed and op.error_style == "status":
        # The handler raised before a response code was set.
        span.record_exception(TimeoutError("downstream call timed out"))
        span.set_status(Status(StatusCode.ERROR, "downstream call timed out"))
    elif failed:
        span.set_attribute("http.response.status_code", random.choice([500, 502, 503]))
    else:
        span.set_attribute("http.response.status_code", 200)
    span.end(end_time=end_ns)
    return failed


def make_calls(tracers, service: str, op: Operation, burst: bool, outage: bool, span,
               start_ns: int, end_ns: int) -> bool:
    """The request's calls, one after another inside its span, each a CLIENT span.

    Returns whether its GET /me call failed (a request with none returns False).
    """
    outage_call_failed = False
    context = trace.set_span_in_context(span)
    slot = (end_ns - start_ns) * 0.8 / max(len(op.calls), 1)
    at = start_ns + (end_ns - start_ns) // 10
    for call in op.calls:
        call_ns = int(slot * random.uniform(0.5, 0.95))
        client = tracers[service].start_span(call.name, kind=SpanKind.CLIENT, start_time=at, context=context)
        for key, value in call.attributes:
            client.set_attribute(key, value)
        if call.service is not None:
            client.set_attribute("server.address", call.service)
            callee = OPERATIONS[(call.service, call.name)]
            margin = max(call_ns // 20, 1)
            failed = emit(tracers, call.service, callee, burst, outage,
                          parent=trace.set_span_in_context(client), window=(at + margin, at + call_ns - margin))
            if (call.service, call.name) == OUTAGE_OPERATION:
                outage_call_failed = outage_call_failed or failed
        else:
            failed = random.random() < call.error_rate
        if failed:
            client.set_status(Status(StatusCode.ERROR, f"{call.name} failed"))
        client.end(end_time=at + call_ns)
        at += int(slot)
    return outage_call_failed


def main() -> None:
    headers = {"X-AgentTel-API-Key": read_ingest_key()}
    providers = {}
    for service in SERVICES:
        provider = TracerProvider(resource=Resource.create({
            "service.name": service,
            "service.version": "1.0.0",
            "deployment.environment.name": "demo",
        }))
        # Endpoint, protocol and compression come from OTEL_EXPORTER_OTLP_*.
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(headers=headers)))
        providers[service] = provider
    tracers = {service: provider.get_tracer("traffic-generator") for service, provider in providers.items()}

    running = True
    outage_until = 0.0

    def stop(*_):
        nonlocal running
        running = False

    def start_demo_outage(*_):
        nonlocal outage_until
        outage_until = start_outage(time.time())

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    if hasattr(signal, "SIGUSR1"):  # Windows has none
        signal.signal(signal.SIGUSR1, start_demo_outage)

    started = last_report = time.time()
    sent = 0
    announced_until = 0.0  # none announced; a signal before the loop is announced on its first tick
    outage = False
    log.info("Sending demo traffic for %s to %s", ", ".join(SERVICES),
             os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "the default OTLP endpoint"))
    while running:
        now = time.time()
        burst = in_burst(started, now)
        until = outage_until  # read once: the signal handler can change it at any time
        was_outage, outage = outage, in_outage(until, now)
        if until != announced_until:
            announced_until = until
            log.info("Demo outage started by hand: accounts GET /me fails every request for 5 minutes")
        elif was_outage and not outage:
            log.info("Demo outage over")
        for service, operations in SERVICES.items():
            for op in operations:
                op._due += op.per_second * TICK_SECONDS * random.uniform(0.8, 1.2)
                while op._due >= 1:
                    op._due -= 1
                    emit(tracers, service, op, burst, outage)
                    sent += 1
        if now - last_report >= 60:
            log.info("%d requests sent%s", sent, " (POST /payments error burst)" if burst else "")
            last_report = now
        time.sleep(TICK_SECONDS)

    for provider in providers.values():
        provider.shutdown()  # flushes what's left


if __name__ == "__main__":
    main()
