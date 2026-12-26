"""Ingest checks the key before it reads a body, and reads no more than MAX_BODY_BYTES of one.

FastAPI reads and parses a route's body before it resolves the route's dependencies, so the key check
(a dependency) ran only once a body of any size was in memory, and uncompressed OTLP/JSON had no size
cap at all. Each request here is driven through the ASGI app by hand, so the test sees how much of the
body the app asked for.
"""

from __future__ import annotations

import gzip
import json

import pytest
from httpx import AsyncClient

from agenttel_server.api import ingest, otlp_codec
from agenttel_server.config import settings
from agenttel_server.main import app
from agenttel_server.platform.telemetry.ingestion import IngestOutcome

CAP = 4096
CHUNK = 1024


@pytest.fixture
def small_cap(monkeypatch):
    monkeypatch.setattr(otlp_codec, "MAX_BODY_BYTES", CAP)


@pytest.fixture
async def key(client: AsyncClient, monkeypatch) -> str:
    resp = await client.post(
        "/api/data-sources/keys", json={"name": "body-limit", "client_name": "TestClient", "environment": "test"},
    )
    monkeypatch.setattr(settings, "auth_enabled", True)
    return resp.json()["data"]["raw_key"]


@pytest.fixture
def stored(monkeypatch) -> list[list[dict]]:
    seen: list[list[dict]] = []

    async def capture(spans):
        seen.append(spans)
        return IngestOutcome(accepted=len(spans))

    monkeypatch.setattr(ingest.telemetry_ingestion, "ingest", capture)
    return seen


async def _send(path: str, body: bytes, headers: dict[str, str], *, declare_length: bool = True):
    """POST ``body`` in CHUNK-byte messages; (status, bytes the app read, response body)."""
    raw_headers = [(name.lower().encode(), value.encode()) for name, value in headers.items()]
    if declare_length:
        raw_headers.append((b"content-length", str(len(body)).encode()))
    chunks = [body[i:i + CHUNK] for i in range(0, len(body), CHUNK)] or [b""]
    read, taken = 0, 0
    answer: dict = {"status": None, "body": b""}

    async def receive():
        nonlocal read, taken
        if taken >= len(chunks):
            return {"type": "http.disconnect"}
        chunk = chunks[taken]
        taken += 1
        read += len(chunk)
        return {"type": "http.request", "body": chunk, "more_body": taken < len(chunks)}

    async def send(message):
        if message["type"] == "http.response.start":
            answer["status"] = message["status"]
        elif message["type"] == "http.response.body":
            answer["body"] += message.get("body", b"")

    scope = {
        "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": "POST", "scheme": "http",
        "path": path, "raw_path": path.encode(), "query_string": b"", "root_path": "",
        "headers": raw_headers, "client": ("192.0.2.40", 40000), "server": ("test", 80),
    }
    await app(scope, receive, send)
    return answer["status"], read, answer["body"]


def _spans_json(size: int) -> bytes:
    """An OTLP/JSON body of about ``size`` bytes: one span whose name pads it out."""
    span = {"traceId": "a" * 32, "spanId": "b" * 16, "name": "x" * max(size - 300, 1),
            "startTimeUnixNano": "1", "endTimeUnixNano": "2"}
    return json.dumps({"resourceSpans": [{"resource": {"attributes": []}, "scopeSpans": [{"spans": [span]}]}]}).encode()


# --- the key first ---------------------------------------------------------------------------------


@pytest.mark.parametrize("content_type", ["application/json", "application/x-protobuf"])
async def test_no_key_is_refused_before_the_body_is_read(key, small_cap, content_type):
    status, read, _ = await _send("/v1/traces", b"\x00" * (CAP * 3), {"content-type": content_type})
    assert status == 401
    assert read == 0


async def test_a_wrong_key_is_refused_before_the_body_is_read(key, small_cap):
    body = _spans_json(CAP * 3)
    status, read, _ = await _send("/v1/traces", body, {"content-type": "application/json", "x-agenttel-api-key": "at_wrong"})
    assert status == 401
    assert read == 0


async def test_the_simple_span_route_checks_the_key_first_too(key, small_cap):
    status, read, _ = await _send("/api/ingest/spans", b"{" * (CAP * 3), {"content-type": "application/json"})
    assert status == 401
    assert read == 0


# --- the size cap ------------------------------------------------------------------------------------


async def test_uncompressed_json_over_the_cap_is_413(key, small_cap, stored):
    body = _spans_json(CAP * 4)
    status, read, text = await _send(
        "/v1/traces", body, {"content-type": "application/json", "x-agenttel-api-key": key}, declare_length=False,
    )
    assert status == 413, text
    assert read <= CAP + CHUNK  # it stopped reading once past the cap
    assert stored == []


async def test_a_declared_length_over_the_cap_is_413_unread(key, small_cap, stored):
    status, read, _ = await _send(
        "/v1/traces", _spans_json(CAP * 4), {"content-type": "application/json", "x-agenttel-api-key": key},
    )
    assert status == 413
    assert read == 0


async def test_a_compressed_body_over_the_cap_is_413_while_read(key, small_cap, stored):
    import os

    body = gzip.compress(os.urandom(CAP * 4))  # random bytes barely compress
    status, read, _ = await _send(
        "/v1/traces", body,
        {"content-type": "application/x-protobuf", "content-encoding": "gzip", "x-agenttel-api-key": key},
        declare_length=False,
    )
    assert status == 413
    assert read <= CAP + CHUNK


async def test_the_simple_span_route_is_capped_too(key, small_cap):
    body = json.dumps({"spans": [{"service_name": "s", "operation_name": "x" * (CAP * 4)}]}).encode()
    status, read, _ = await _send(
        "/api/ingest/spans", body, {"content-type": "application/json", "x-agenttel-api-key": key}, declare_length=False,
    )
    assert status == 413
    assert read <= CAP + CHUNK


# --- what fits still goes in ------------------------------------------------------------------------


async def test_a_body_under_the_cap_is_ingested_with_its_key(key, small_cap, stored):
    body = _spans_json(CAP // 2)
    status, _, text = await _send("/v1/traces", body, {"content-type": "application/json", "x-agenttel-api-key": key})
    assert status == 200, text
    assert len(stored) == 1 and len(stored[0]) == 1


async def test_a_gzip_body_under_the_cap_is_ingested(key, small_cap, stored):
    body = gzip.compress(_spans_json(CAP // 2))
    status, _, text = await _send(
        "/v1/traces", body,
        {"content-type": "application/json", "content-encoding": "gzip", "x-agenttel-api-key": key},
    )
    assert status == 200, text
    assert len(stored) == 1
