"""Load shedding on ingest routes, and ingest's exemption from per-IP limits."""

from __future__ import annotations

import asyncio

from fastapi.middleware.cors import CORSMiddleware
from httpx import ASGITransport, AsyncClient
from prometheus_client import REGISTRY
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route

from agenttel_server.config import settings
from agenttel_server.main import app as real_app
from agenttel_server.middleware.load_shedding import IngestLoadShedding
from agenttel_server.middleware.rate_limit_tenant import TenantRateLimitMiddleware
from agenttel_server.platform.context import set_tenant_id


def _blocking_app(release: asyncio.Event, entered: asyncio.Event) -> Starlette:
    async def slow(request: Request) -> JSONResponse:
        entered.set()
        await release.wait()
        return JSONResponse({"ok": True})

    async def fast(request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    return Starlette(routes=[
        Route("/v1/traces", slow, methods=["POST"]),
        Route("/api/ingest/spans", fast, methods=["POST"]),
        Route("/api/ingest/stats", fast),
        Route("/api/services", fast),
    ])


async def test_requests_past_the_cap_are_shed_with_retry_after(monkeypatch):
    monkeypatch.setattr(settings, "ingest_max_inflight", 1)
    release, entered = asyncio.Event(), asyncio.Event()
    shedder = IngestLoadShedding(_blocking_app(release, entered))
    shed_before = REGISTRY.get_sample_value("agenttel_ingest_shed_total", {"route": "/api/ingest/spans"}) or 0
    async with AsyncClient(transport=ASGITransport(app=shedder), base_url="http://test") as client:
        first = asyncio.create_task(client.post("/v1/traces"))
        await entered.wait()

        shed = await client.post("/api/ingest/spans")
        assert shed.status_code == 503
        assert 1 <= int(shed.headers["Retry-After"]) <= 5
        assert shed.json() == {"data": None, "error": "Ingest is busy; retry shortly"}
        assert (await client.get("/api/services")).status_code == 200  # only ingest routes are capped
        assert (await client.get("/api/ingest/stats")).status_code == 200  # the UI's stats page isn't ingest
        assert REGISTRY.get_sample_value("agenttel_ingest_shed_total", {"route": "/api/ingest/spans"}) == shed_before + 1

        release.set()
        assert (await first).status_code == 200
        assert shedder.in_flight == 0
        assert (await client.post("/api/ingest/spans")).status_code == 200


async def test_a_cap_of_zero_never_sheds(monkeypatch):
    monkeypatch.setattr(settings, "ingest_max_inflight", 0)
    release, entered = asyncio.Event(), asyncio.Event()
    shedder = IngestLoadShedding(_blocking_app(release, entered))
    async with AsyncClient(transport=ASGITransport(app=shedder), base_url="http://test") as client:
        first = asyncio.create_task(client.post("/v1/traces"))
        await entered.wait()
        assert (await client.post("/api/ingest/spans")).status_code == 200
        release.set()
        await first


async def test_a_failing_handler_still_frees_its_slot(monkeypatch):
    monkeypatch.setattr(settings, "ingest_max_inflight", 1)

    async def boom(request: Request) -> JSONResponse:
        raise RuntimeError("handler failed")

    shedder = IngestLoadShedding(Starlette(routes=[Route("/v1/traces", boom, methods=["POST"])]))
    async with AsyncClient(transport=ASGITransport(app=shedder, raise_app_exceptions=False),
                           base_url="http://test") as client:
        await client.post("/v1/traces")
    assert shedder.in_flight == 0


async def test_ingest_is_not_limited_per_client_ip():
    async def ok(request: Request) -> JSONResponse:
        return JSONResponse({"ok": True})

    limited = TenantRateLimitMiddleware(
        Starlette(routes=[Route("/v1/traces", ok, methods=["POST"]), Route("/api/services", ok)]),
        default_rpm=1,
    )
    set_tenant_id("default")  # no tenant yet: ingest resolves it from the key, after this middleware
    async with AsyncClient(transport=ASGITransport(app=limited), base_url="http://test") as client:
        for _ in range(5):
            assert (await client.post("/v1/traces")).status_code == 200  # one collector, many services
        assert (await client.get("/api/services")).status_code == 200
        assert (await client.get("/api/services")).status_code == 429


def test_the_app_sheds_inside_cors():
    order = [m.cls for m in real_app.user_middleware]  # outermost first
    assert order.index(CORSMiddleware) < order.index(IngestLoadShedding)
