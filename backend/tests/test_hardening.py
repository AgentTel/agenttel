"""Tests for production-hardening middleware and enhanced health check."""

from __future__ import annotations

import json
import time

import pytest
from httpx import AsyncClient

from app.main import app
from app.middleware.correlation import get_request_id
from app.middleware.rate_limit import RateLimitMiddleware


def _find_rate_limiter() -> RateLimitMiddleware | None:
    """Walk the middleware stack to find the RateLimitMiddleware instance."""
    obj = app.middleware_stack
    while obj is not None:
        if isinstance(obj, RateLimitMiddleware):
            return obj
        obj = getattr(obj, "app", None)
    return None

# ------------------------------------------------------------------
# Correlation ID middleware
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_response_has_x_request_id(client: AsyncClient):
    """Every response should carry an X-Request-ID header."""
    response = await client.get("/health")
    assert response.status_code == 200
    assert "x-request-id" in response.headers


@pytest.mark.asyncio
async def test_generated_request_id_is_ulid(client: AsyncClient):
    """When the caller omits X-Request-ID, the server generates a ULID."""
    response = await client.get("/health")
    rid = response.headers["x-request-id"]
    # ULIDs are 26 uppercase Crockford Base32 characters
    assert len(rid) == 26


@pytest.mark.asyncio
async def test_echoed_request_id(client: AsyncClient):
    """When the caller provides X-Request-ID it should be echoed back."""
    custom_id = "my-trace-42"
    response = await client.get("/health", headers={"X-Request-ID": custom_id})
    assert response.headers["x-request-id"] == custom_id


@pytest.mark.asyncio
async def test_different_requests_get_different_ids(client: AsyncClient):
    """Two requests without an explicit ID should each get a unique ULID."""
    r1 = await client.get("/health")
    r2 = await client.get("/health")
    assert r1.headers["x-request-id"] != r2.headers["x-request-id"]


@pytest.mark.asyncio
async def test_get_request_id_outside_request():
    """Outside a request context, get_request_id() returns None."""
    assert get_request_id() is None


# ------------------------------------------------------------------
# Rate limiting
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_requests_under_limit_pass(client: AsyncClient):
    """Normal traffic volume should succeed."""
    for _ in range(5):
        response = await client.get("/health")
        assert response.status_code == 200


@pytest.mark.asyncio
async def test_rate_limit_returns_429(client: AsyncClient):
    """Exceeding the per-IP bucket should return 429."""
    # Pre-drain the bucket so the next request is rate-limited.
    limiter = _find_rate_limiter()
    assert limiter is not None
    # httpx ASGITransport defaults client to ("127.0.0.1", ...).
    # Also cover "unknown" in case client is None.
    now = time.monotonic()
    for ip in ("127.0.0.1", "unknown"):
        limiter._buckets[ip] = (0.0, now)

    response = await client.get("/health")
    assert response.status_code == 429
    body = response.json()
    assert body["error"] == "Rate limit exceeded"


@pytest.mark.asyncio
async def test_rate_limit_429_has_json_content_type(client: AsyncClient):
    """The 429 response must be valid JSON with correct content-type."""
    limiter = _find_rate_limiter()
    assert limiter is not None
    now = time.monotonic()
    for ip in ("127.0.0.1", "unknown"):
        limiter._buckets[ip] = (0.0, now)

    resp = await client.get("/health")
    assert resp.status_code == 429
    assert "application/json" in resp.headers.get("content-type", "")


# ------------------------------------------------------------------
# Enhanced health check
# ------------------------------------------------------------------


@pytest.mark.asyncio
async def test_health_status_field(client: AsyncClient):
    """Health response should include a status field."""
    response = await client.get("/health")
    data = response.json()
    assert data["status"] in ("ok", "degraded")


@pytest.mark.asyncio
async def test_health_database_field(client: AsyncClient):
    """Health response should report database connectivity."""
    response = await client.get("/health")
    data = response.json()
    assert data["database"]["status"] in ("connected", "unavailable")


@pytest.mark.asyncio
async def test_health_agents_field(client: AsyncClient):
    """Health response should include agent counts."""
    response = await client.get("/health")
    data = response.json()
    assert "agents" in data
    assert "total" in data["agents"]
    assert "running" in data["agents"]
    assert isinstance(data["agents"]["total"], int)
    assert isinstance(data["agents"]["running"], int)


@pytest.mark.asyncio
async def test_health_uptime_field(client: AsyncClient):
    """Health response should include uptime_seconds as a non-negative number."""
    response = await client.get("/health")
    data = response.json()
    assert "uptime_seconds" in data
    assert isinstance(data["uptime_seconds"], (int, float))
    assert data["uptime_seconds"] >= 0


@pytest.mark.asyncio
async def test_health_database_connected(client: AsyncClient):
    """With in-memory DB initialized, health should report connected."""
    response = await client.get("/health")
    data = response.json()
    assert data["status"] == "ok"
    assert data["database"]["status"] == "connected"


# ------------------------------------------------------------------
# Structured JSON logging
# ------------------------------------------------------------------


def test_json_formatter_output():
    """JSONFormatter should produce valid JSON with expected keys."""
    import logging
    from io import StringIO

    from app.core.logging import JSONFormatter

    handler = logging.StreamHandler(StringIO())
    handler.setFormatter(JSONFormatter())
    test_logger = logging.getLogger("test.json_formatter")
    test_logger.addHandler(handler)
    test_logger.setLevel(logging.DEBUG)

    test_logger.info("hello world")

    output = handler.stream.getvalue().strip()
    parsed = json.loads(output)
    assert parsed["level"] == "INFO"
    assert parsed["message"] == "hello world"
    assert parsed["logger"] == "test.json_formatter"
    assert "timestamp" in parsed

    test_logger.removeHandler(handler)
