"""Demo traffic for the AgentTel quickstart, sent with the plain OpenTelemetry SDK.

Three services, each with a few HTTP operations, at a steady rate with a small
error rate. Errors arrive both ways real apps report them: a span status of
ERROR, and an HTTP 5xx on a server span. Every 20 minutes, starting 15 minutes
in, POST /payments fails a quarter of its requests for 3 minutes, so error
budgets and burn rates have something to show.

    minute   0 ────────── 15 ── 18 ─────────────── 35 ── 38 ──── …
             steady       burst                    burst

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


@dataclass
class Operation:
    method: str
    route: str
    per_second: float  # steady request rate
    median_ms: float  # latency is log-normal around this
    error_rate: float
    error_style: str  # "status": span status ERROR; "http": HTTP 5xx, status unset
    bursts: bool = False
    _due: float = 0.0  # fractional requests carried to the next tick

    @property
    def name(self) -> str:
        return f"{self.method} {self.route}"


SERVICES: dict[str, list[Operation]] = {
    "storefront": [
        Operation("GET", "/products", 3.0, 40, 0.002, "http"),
        Operation("GET", "/products/{id}", 2.0, 25, 0.001, "http"),
        Operation("POST", "/cart", 1.0, 60, 0.005, "status"),
    ],
    "checkout": [
        Operation("POST", "/checkout", 0.8, 180, 0.005, "status"),
        Operation("POST", "/payments", 0.8, 250, 0.003, "http", bursts=True),
        Operation("GET", "/orders/{id}", 1.0, 35, 0.001, "http"),
    ],
    "accounts": [
        Operation("POST", "/login", 1.0, 90, 0.01, "http"),
        Operation("GET", "/me", 2.0, 15, 0.0005, "status"),
    ],
}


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


def emit(tracer, op: Operation, burst: bool) -> None:
    """One server span for one request, ending now."""
    duration_ms = random.lognormvariate(0, 0.5) * op.median_ms
    end_ns = time.time_ns()
    start_ns = end_ns - int(duration_ms * 1_000_000)
    error_rate = BURST_ERROR_RATE if burst else op.error_rate
    failed = random.random() < error_rate

    span = tracer.start_span(op.name, kind=SpanKind.SERVER, start_time=start_ns)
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

    def stop(*_):
        nonlocal running
        running = False

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    started = last_report = time.time()
    sent = 0
    log.info("Sending demo traffic for %s to %s", ", ".join(SERVICES),
             os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT", "the default OTLP endpoint"))
    while running:
        now = time.time()
        burst = in_burst(started, now)
        for service, operations in SERVICES.items():
            for op in operations:
                op._due += op.per_second * TICK_SECONDS * random.uniform(0.8, 1.2)
                while op._due >= 1:
                    op._due -= 1
                    emit(tracers[service], op, burst and op.bursts)
                    sent += 1
        if now - last_report >= 60:
            log.info("%d spans sent%s", sent, " (POST /payments error burst)" if burst else "")
            last_report = now
        time.sleep(TICK_SECONDS)

    for provider in providers.values():
        provider.shutdown()  # flushes what's left


if __name__ == "__main__":
    main()
