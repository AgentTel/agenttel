"""Load shedding for ingest routes.

    request to /v1/* or /api/ingest/spans
      │ fewer than INGEST_MAX_INFLIGHT in flight ──▶ handled (counted until it returns)
      └ at the cap ──▶ 503 + Retry-After (1–5 s, jittered), before the body is read

The cap is per process: N workers or replicas take N times as much. OTLP
exporters retry a 503, so a burst waits at the client instead of piling up
here. A pure ASGI middleware, so a shed request costs no body read or parse.
It also records every ingest request's status code for /metrics (prometheus.py).
"""

from __future__ import annotations

import json
import random
import time

from starlette.types import ASGIApp, Message, Receive, Scope, Send

from agenttel_server.config import settings
from agenttel_server.platform import prometheus

# The ingest routes (not /api/ingest/stats, which is the UI's).
INGEST_PATH_PREFIXES = ("/v1/", "/api/ingest/spans")

_SHED_BODY = json.dumps({"data": None, "error": "Ingest is busy; retry shortly"}).encode()


class IngestLoadShedding:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app
        self.in_flight = 0

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or not scope["path"].startswith(INGEST_PATH_PREFIXES):
            await self.app(scope, receive, send)
            return
        route = prometheus.route_label(scope["path"])
        cap = settings.ingest_max_inflight
        if cap > 0 and self.in_flight >= cap:
            prometheus.INGEST_SHED.labels(route).inc()
            prometheus.INGEST_REQUESTS.labels(route, "503").inc()
            await send({
                "type": "http.response.start",
                "status": 503,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"retry-after", str(random.randint(1, 5)).encode()),  # noqa: S311 - jitter, not crypto
                ],
            })
            await send({"type": "http.response.body", "body": _SHED_BODY})
            return
        status = {"code": "500"}  # if the app fails before it answers

        async def recording_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                status["code"] = str(message["status"])
            await send(message)

        self.in_flight += 1
        prometheus.INGEST_IN_FLIGHT.inc()
        started = time.perf_counter()
        try:
            await self.app(scope, receive, recording_send)
        finally:
            self.in_flight -= 1
            prometheus.INGEST_IN_FLIGHT.dec()
            prometheus.INGEST_REQUESTS.labels(route, status["code"]).inc()
            prometheus.INGEST_REQUEST_SECONDS.labels(route).observe(time.perf_counter() - started)
