"""OTLP logs ingestion tests — /v1/logs endpoint with persistence and event routing."""

from __future__ import annotations

from httpx import AsyncClient

from agenttel_server.models.telemetry_store import LogQuery
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.telemetry_store import telemetry_store


async def _logs(service_name: str) -> list[dict]:
    """Stored log records for a service, newest first, as dicts (``severity`` is the text)."""
    records = await telemetry_store.search_logs(get_tenant_id(), LogQuery(service_name=service_name))
    return [{"severity": r.severity_text, **r.model_dump()} for r in records]


async def _create_key(client: AsyncClient) -> str:
    """Helper: create an ingest key and return the raw key."""
    resp = await client.post(
        "/api/data-sources/keys",
        json={"name": "log-test-key", "client_name": "TestClient", "environment": "test"},
    )
    return resp.json()["data"]["raw_key"]


def _otlp_logs_payload(
    service_name: str,
    severity: str = "INFO",
    body: str = "test log message",
    trace_id: str = "",
    span_id: str = "",
    attributes: list | None = None,
) -> dict:
    """Build an OTLP ExportLogsServiceRequest payload."""
    log_record: dict = {
        "severityText": severity,
        "body": {"stringValue": body},
    }
    if trace_id:
        log_record["traceId"] = trace_id
    if span_id:
        log_record["spanId"] = span_id
    if attributes:
        log_record["attributes"] = attributes

    return {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": service_name}},
                    ],
                },
                "scopeLogs": [
                    {"logRecords": [log_record]},
                ],
            },
        ],
    }


async def test_otlp_logs_basic(client: AsyncClient):
    key = await _create_key(client)

    resp = await client.post(
        "/v1/logs",
        json=_otlp_logs_payload("log-svc", "ERROR", "something broke"),
        headers={"X-AgentTel-API-Key": key},
    )

    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["processed"] == 1

    # Verify persistence in telemetry_events table
    events = await _logs("log-svc")
    assert len(events) >= 1
    assert events[0]["severity"] == "ERROR"
    assert events[0]["body"] == "something broke"


async def test_otlp_logs_multiple_services(client: AsyncClient):
    key = await _create_key(client)

    payload = {
        "resourceLogs": [
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": "svc-x"}},
                    ],
                },
                "scopeLogs": [
                    {
                        "logRecords": [
                            {"severityText": "WARN", "body": {"stringValue": "warn1"}},
                            {"severityText": "ERROR", "body": {"stringValue": "err1"}},
                        ],
                    },
                ],
            },
            {
                "resource": {
                    "attributes": [
                        {"key": "service.name", "value": {"stringValue": "svc-y"}},
                    ],
                },
                "scopeLogs": [
                    {
                        "logRecords": [
                            {"severityText": "INFO", "body": {"stringValue": "info1"}},
                        ],
                    },
                ],
            },
        ],
    }

    resp = await client.post(
        "/v1/logs",
        json=payload,
        headers={"X-AgentTel-API-Key": key},
    )

    assert resp.status_code == 200
    assert resp.json()["data"]["processed"] == 3

    events_x = await _logs("svc-x")
    events_y = await _logs("svc-y")
    assert len(events_x) == 2
    assert len(events_y) == 1


async def test_otlp_logs_with_trace_context(client: AsyncClient):
    key = await _create_key(client)

    resp = await client.post(
        "/v1/logs",
        json=_otlp_logs_payload(
            "trace-log-svc",
            "DEBUG",
            "traced log",
            trace_id="abc123",
            span_id="def456",
        ),
        headers={"X-AgentTel-API-Key": key},
    )

    assert resp.status_code == 200
    events = await _logs("trace-log-svc")
    assert len(events) == 1
    assert events[0]["trace_id"] == "abc123"
    assert events[0]["span_id"] == "def456"


async def test_otlp_logs_empty_payload(client: AsyncClient):
    key = await _create_key(client)

    resp = await client.post(
        "/v1/logs",
        json={"resourceLogs": []},
        headers={"X-AgentTel-API-Key": key},
    )

    assert resp.status_code == 200
    assert resp.json()["data"]["processed"] == 0
