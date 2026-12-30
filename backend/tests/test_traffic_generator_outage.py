"""The demo traffic generator's hand-started outage (examples/traffic-generator/app.py).

SIGUSR1 starts 5 minutes in which every accounts GET /me request fails, and a storefront or
checkout request whose GET /me call failed fails with it; any other failed call stays with the
call. Outside the outage a failed call stays with the call, so the callers' error rates are their
own, and the POST /payments burst keeps its schedule.
"""

from __future__ import annotations

import dataclasses
import importlib.util
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import SimpleSpanProcessor
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from opentelemetry.trace import SpanKind, StatusCode

APP = Path(__file__).resolve().parents[2] / "examples" / "traffic-generator" / "app.py"


def _load_app():
    spec = importlib.util.spec_from_file_location("traffic_generator_app", APP)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


app = _load_app()


@pytest.fixture
def no_chance(monkeypatch):
    """Every draw lands mid-range, so only an operation whose error rate is 1.0 fails on its own."""
    monkeypatch.setattr(app, "random", SimpleNamespace(
        random=lambda: 0.5,
        lognormvariate=lambda mu, sigma: 1.0,
        uniform=lambda a, b: (a + b) / 2,
        randint=lambda a, b: a,
        choice=lambda options: options[0],
    ))


@pytest.fixture
def tracers():
    exporter = InMemorySpanExporter()
    providers = {}
    for service in app.SERVICES:
        provider = TracerProvider(resource=Resource.create({"service.name": service}))
        provider.add_span_processor(SimpleSpanProcessor(exporter))
        providers[service] = provider
    yield {service: p.get_tracer("test") for service, p in providers.items()}, exporter
    for provider in providers.values():
        provider.shutdown()


def _emit(tracers, service: str, operation: str, *, outage: bool, burst: bool = False):
    tracer_map, exporter = tracers
    exporter.clear()
    failed = app.emit(tracer_map, service, app.OPERATIONS[(service, operation)], burst, outage)
    return failed, exporter.get_finished_spans()


def _status(spans, name: str, kind: SpanKind) -> StatusCode:
    (span,) = [s for s in spans if s.name == name and s.kind == kind]
    return span.status.status_code


def _http_status(spans, name: str):
    (span,) = [s for s in spans if s.name == name and s.kind == SpanKind.SERVER]
    return span.attributes.get("http.response.status_code")


def _failing(call):
    """The same leaf call (Call is frozen), failing every time."""
    return dataclasses.replace(call, error_rate=1.0)


def test_an_outage_lasts_5_minutes_and_a_second_start_restarts_them():
    until = app.start_outage(1_000.0)
    assert until == 1_300.0
    assert app.in_outage(until, 1_000.0)
    assert app.in_outage(until, 1_299.9)
    assert not app.in_outage(until, 1_300.0)

    restarted = app.start_outage(1_200.0)
    assert restarted == 1_500.0
    assert app.in_outage(restarted, 1_400.0)
    assert not app.in_outage(restarted, 1_500.0)


def test_no_outage_runs_until_one_is_started():
    assert not app.in_outage(0.0, 1_000.0)


def test_the_payments_burst_keeps_its_schedule():
    started = 10_000.0
    at = {minute: app.in_burst(started, started + minute * 60) for minute in
          (0, 14.9, 15, 17.9, 18, 34.9, 35, 37.9, 38, 55, 58)}
    assert at == {0: False, 14.9: False, 15: True, 17.9: True, 18: False, 34.9: False,
                  35: True, 37.9: True, 38: False, 55: True, 58: False}


@pytest.mark.parametrize(("service", "operation"), [("storefront", "POST /cart"),
                                                    ("checkout", "POST /checkout")])
def test_in_the_outage_a_caller_fails_with_its_get_me_call(no_chance, tracers, service, operation):
    failed, spans = _emit(tracers, service, operation, outage=True)

    assert failed
    assert _status(spans, operation, SpanKind.SERVER) == StatusCode.ERROR
    assert _status(spans, "GET /me", SpanKind.CLIENT) == StatusCode.ERROR
    assert _status(spans, "GET /me", SpanKind.SERVER) == StatusCode.ERROR


def test_in_the_outage_get_me_fails_on_its_own(no_chance, tracers):
    failed, spans = _emit(tracers, "accounts", "GET /me", outage=True)

    assert failed
    assert _status(spans, "GET /me", SpanKind.SERVER) == StatusCode.ERROR
    assert _status(spans, "GET session", SpanKind.CLIENT) == StatusCode.UNSET


@pytest.mark.parametrize(("service", "operation"), [("storefront", "GET /products"),
                                                    ("checkout", "POST /payments"),
                                                    ("accounts", "POST /login")])
def test_the_outage_leaves_requests_without_a_get_me_call_alone(no_chance, tracers, service, operation):
    failed, spans = _emit(tracers, service, operation, outage=True)

    assert not failed
    assert _http_status(spans, operation) == 200
    assert all(s.status.status_code == StatusCode.UNSET for s in spans)


@pytest.mark.parametrize(("service", "operation"), [("storefront", "GET /products"),
                                                    ("storefront", "GET /products/{id}"),
                                                    ("checkout", "POST /payments"),
                                                    ("checkout", "GET /orders/{id}"),
                                                    ("accounts", "POST /login")])
def test_in_the_outage_a_failed_leaf_call_stays_with_the_call(
    no_chance, tracers, monkeypatch, service, operation,
):
    op = app.OPERATIONS[(service, operation)]
    assert op.calls and all(call.service is None for call in op.calls)
    monkeypatch.setattr(op, "calls", tuple(_failing(call) for call in op.calls))

    failed, spans = _emit(tracers, service, operation, outage=True)

    assert not failed
    assert _status(spans, operation, SpanKind.SERVER) == StatusCode.UNSET
    assert _http_status(spans, operation) == 200
    for call in op.calls:
        assert _status(spans, call.name, SpanKind.CLIENT) == StatusCode.ERROR


def test_in_the_outage_a_failed_orders_call_stays_with_the_checkout(
    no_chance, tracers, monkeypatch,
):
    # The outage fails every GET /me call, so the orders call is tried on its own.
    op = app.OPERATIONS[("checkout", "POST /checkout")]
    assert [call.name for call in op.calls] == ["GET /me", app.DB_ORDERS.name]
    monkeypatch.setattr(op, "calls", (_failing(app.DB_ORDERS),))

    failed, spans = _emit(tracers, "checkout", "POST /checkout", outage=True)

    assert not failed
    assert _status(spans, "POST /checkout", SpanKind.SERVER) == StatusCode.UNSET
    assert _status(spans, app.DB_ORDERS.name, SpanKind.CLIENT) == StatusCode.ERROR


def test_in_the_outage_a_failed_call_to_another_accounts_operation_stays_with_the_call(
    no_chance, tracers, monkeypatch,
):
    monkeypatch.setattr(app.OPERATIONS[("storefront", "POST /cart")], "calls",
                        (app.Call("POST /login", "accounts"),))
    monkeypatch.setattr(app.OPERATIONS[("accounts", "POST /login")], "error_rate", 1.0)

    failed, spans = _emit(tracers, "storefront", "POST /cart", outage=True)

    assert not failed
    assert _status(spans, "POST /login", SpanKind.CLIENT) == StatusCode.ERROR
    assert _http_status(spans, "POST /login") in (500, 502, 503)
    assert _status(spans, "POST /cart", SpanKind.SERVER) == StatusCode.UNSET


@pytest.mark.parametrize(("service", "operation"), [("storefront", "POST /cart"),
                                                    ("checkout", "POST /checkout")])
def test_outside_the_outage_a_failed_get_me_call_stays_with_the_call(
    no_chance, tracers, monkeypatch, service, operation,
):
    monkeypatch.setattr(app.OPERATIONS[("accounts", "GET /me")], "error_rate", 1.0)

    failed, spans = _emit(tracers, service, operation, outage=False)

    assert not failed
    assert _status(spans, "GET /me", SpanKind.SERVER) == StatusCode.ERROR
    assert _status(spans, "GET /me", SpanKind.CLIENT) == StatusCode.ERROR
    assert _status(spans, operation, SpanKind.SERVER) == StatusCode.UNSET
    assert _http_status(spans, operation) == 200


def test_outside_the_outage_nothing_fails_without_a_failed_draw(no_chance, tracers):
    for service, name in app.OPERATIONS:
        failed, spans = _emit(tracers, service, name, outage=False)
        assert not failed, name
        assert all(s.status.status_code == StatusCode.UNSET for s in spans), name


STARTED = "Demo outage started by hand: accounts GET /me fails every request for 5 minutes"
OVER = "Demo outage over"


def _run_main(monkeypatch, *, outages_at: tuple[float, ...], seconds: float, sigusr1: bool = True):
    """Run main() on a fake clock, with its handlers called while it sleeps instead of real signals.

    Returns the handlers it set, by signal name, and each request's time since the start with
    whether it was sent in an outage.
    """
    names = ["SIGTERM", "SIGINT", *(["SIGUSR1"] if sigusr1 else [])]
    handlers, sent = {}, []
    begun = 1_000_000.0
    clock = SimpleNamespace(now=begun)
    due = list(outages_at)

    def sleep(tick):
        clock.now += tick
        while due and clock.now - begun >= due[0]:
            due.pop(0)
            handlers["SIGUSR1"]("SIGUSR1", None)
        if clock.now - begun >= seconds:
            handlers["SIGTERM"]("SIGTERM", None)

    def emit(_tracers, _service, _op, _burst, outage):
        sent.append((clock.now - begun, outage))
        return False

    monkeypatch.setenv("AGENTTEL_INGEST_KEY", "unused")
    monkeypatch.setattr(app, "OTLPSpanExporter", lambda headers: InMemorySpanExporter())
    monkeypatch.setattr(app, "signal", SimpleNamespace(signal=handlers.__setitem__, **{name: name for name in names}))
    monkeypatch.setattr(app, "time", SimpleNamespace(time=lambda: clock.now, sleep=sleep))
    monkeypatch.setattr(app, "emit", emit)
    app.main()
    return handlers, sent


def _outage_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.getMessage().startswith("Demo outage")]


@pytest.mark.parametrize(("outages_at", "ends_at", "lines"), [
    ((10.0,), 310.0, [STARTED, OVER]),
    ((10.0, 200.0), 500.0, [STARTED, STARTED, OVER]),  # a second signal restarts the 5 minutes
    ((10.0, 400.0), None, [STARTED, OVER, STARTED, OVER]),
])
def test_the_signal_starts_the_outage_and_the_loop_logs_its_start_and_end(
    no_chance, monkeypatch, caplog, outages_at, ends_at, lines,
):
    caplog.set_level("INFO", logger=app.log.name)

    _, sent = _run_main(monkeypatch, outages_at=outages_at, seconds=800.0)

    assert _outage_lines(caplog) == lines
    windows = [(outages_at[0], ends_at)] if ends_at else [(at, at + 300.0) for at in outages_at]
    assert sent
    for at, outage in sent:
        assert outage == any(start <= at < end for start, end in windows), at


def test_without_sigusr1_the_generator_still_starts(no_chance, monkeypatch, caplog):
    caplog.set_level("INFO", logger=app.log.name)

    handlers, sent = _run_main(monkeypatch, outages_at=(), seconds=5.0, sigusr1=False)

    assert set(handlers) == {"SIGTERM", "SIGINT"}
    assert sent
    assert not any(outage for _, outage in sent)
    assert _outage_lines(caplog) == []
