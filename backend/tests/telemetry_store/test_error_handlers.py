"""Telemetry store errors become the same HTTP answers on every route."""

from __future__ import annotations

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel

from agenttel_server.api.telemetry_errors import register_telemetry_error_handlers
from agenttel_server.platform.telemetry_store.base import (
    TelemetryQueryLimitError,
    TelemetryRequestError,
    TelemetryStoreUnavailableError,
)


class Body(BaseModel):
    spans: list[dict]


def _app() -> FastAPI:
    app = FastAPI()
    register_telemetry_error_handlers(app)

    @app.get("/v1/traces-down")
    async def ingest_down():
        raise TelemetryStoreUnavailableError("down")

    @app.get("/api/traces-down")
    async def read_down():
        raise TelemetryStoreUnavailableError("down")

    @app.get("/api/too-expensive")
    async def too_expensive():
        raise TelemetryQueryLimitError("memory limit")

    @app.get("/api/over-limit")
    async def over_limit():
        raise TelemetryRequestError("limit must be between 1 and 100")

    @app.post("/v1/traces")
    async def ingest(body: Body):
        return {}

    @app.post("/api/slos")
    async def ui_route(body: Body):
        return {}

    return app


async def test_store_errors_map_to_http_answers():
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as client:
        ingest = await client.get("/v1/traces-down")
        assert ingest.status_code == 503 and ingest.headers["retry-after"] == "5"
        read = await client.get("/api/traces-down")
        assert read.status_code == 503 and "retry-after" not in read.headers
        assert read.json() == {"data": None, "error": "Telemetry store unavailable; try again shortly"}
        assert (await client.get("/api/too-expensive")).status_code == 422
        bad = await client.get("/api/over-limit")
        assert bad.status_code == 400 and bad.json()["error"] == "limit must be between 1 and 100"


async def test_an_unreadable_ingest_body_is_400_as_otlp_requires():
    async with AsyncClient(transport=ASGITransport(app=_app()), base_url="http://t") as client:
        bad = await client.post("/v1/traces", content=b"not json", headers={"Content-Type": "application/json"})
        assert bad.status_code == 400  # OTLP exporters don't retry a 400; 422 isn't an OTLP code
        assert bad.json()["error"].startswith("Invalid request body: JSON decode error")
        assert (await client.post("/v1/traces", json={"spans": 5})).status_code == 400
        assert (await client.post("/api/slos", json={"spans": 5})).status_code == 422  # other routes unchanged
