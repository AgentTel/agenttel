"""Onboarding: the first-run ingest key, and the checklist that shows data arriving.

    POST /api/onboarding/first-app-key ──▶ makes the tenant's "first-app" key once
    GET  /api/onboarding/first-app-key ──▶ that key, 404 when there's none
        admins only; raw_key until the key's first span or 24 h (platform/ingest_keys.py),
        never in a read-only demo (READ_ONLY_DEMO)
    GET  /api/onboarding/verify-telemetry ──▶ the checklist the first-run screen polls

``otlp_endpoint`` (in all three) is where the user's app sends OTLP: see ``otlp_endpoint()``.
``otlp_network`` (in verify-telemetry) is for an app in a container: see ``otlp_network()``.
"""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse

from agenttel_server.auth.dependencies import PLATFORM_TENANT, get_current_user, require_role
from agenttel_server.auth.models import Role, UserResponse
from agenttel_server.config import settings
from agenttel_server.data.storage import storage
from agenttel_server.models.ingest_key import FirstAppKey
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.ingest_keys import (
    ensure_first_app_key,
    first_app_key,
    is_quickstart_key,
    key_is_revoked,
)
from agenttel_server.platform.ingest_rejections import rejected_keys
from agenttel_server.platform.ingest_stats import ingest_stats
from agenttel_server.platform.telemetry_store import (
    TelemetryQueryLimitError,
    TelemetryStoreUnavailableError,
    telemetry_store,
)
from agenttel_server.platform.telemetry_store.series import MINUTE, floor_to

logger = logging.getLogger(__name__)

router = APIRouter()

# Spans per second and the services sending are measured over this window.
RECENT = timedelta(minutes=5)
CHECK_UNAVAILABLE = "We couldn't read your services just now, so we can't tell what has arrived. Try again in a moment."

# A host as a browser sends it: a name or IPv4 address, or a bracketed IPv6 one, then a port.
_HOST = re.compile(r"^(?:[A-Za-z0-9](?:[A-Za-z0-9.-]{0,252})|\[[0-9A-Fa-f:.]{2,45}\])(?::\d{1,5})?$")
_NAME = re.compile(r"^(?:[A-Za-z0-9](?:[A-Za-z0-9.-]{0,252})|[0-9A-Fa-f:.]{2,45})$")


def _first(header: str | None) -> str:
    """The first value of a header a chain of proxies may have appended to."""
    return (header or "").split(",")[0].strip()


def otlp_endpoint(request: Request) -> str:
    """Where the user's app should send OTLP (``OTEL_EXPORTER_OTLP_ENDPOINT``).

        PUBLIC_OTLP_ENDPOINT set ───────────────▶ it
        X-Forwarded-Proto and X-Forwarded-Host ─▶ <proto>://<host>: the proxy that served
                                                  this page serves /v1/* on the same origin,
                                                  so no ingest port (a forwarded host keeps
                                                  its own port, if it names one)
        otherwise ──────────────────────────────▶ http://<request host>:<OTLP_PORT>, ingest

    Forwarded values that don't look like a scheme and a host are ignored.
    """
    if settings.public_otlp_endpoint.strip():
        return settings.public_otlp_endpoint.strip().rstrip("/")
    proto = _first(request.headers.get("x-forwarded-proto")).lower()
    host = _first(request.headers.get("x-forwarded-host"))
    if proto in {"http", "https"} and _HOST.match(host):
        return f"{proto}://{host}"
    name = request.url.hostname or ""
    if not _NAME.match(name):
        name = "localhost"
    if ":" in name:
        name = f"[{name}]"  # IPv6
    return f"http://{name}:{settings.otlp_port}"


def otlp_network(endpoint: str) -> str | None:
    """The Docker network an app in a container joins to send to http://agenttel:4318.

    None when it needs none: ``endpoint`` isn't this machine's loopback address, so it
    means the same inside a container, or the install has no such network.
    """
    host = urlsplit(endpoint).hostname or ""
    loopback = host in {"localhost", "::1"} or host.startswith("127.")
    return settings.otlp_network.strip() or None if loopback else None


def _may_see_raw_key() -> bool:
    return not settings.read_only_demo


def _no_store(response: Response) -> None:
    """The body can hold a key: no cache keeps it."""
    response.headers["Cache-Control"] = "no-store"


@router.post("/first-app-key")
async def create_first_app_key(
    request: Request,
    response: Response,
    _admin: UserResponse = Depends(require_role(Role.ADMIN)),
) -> dict:
    """Make the tenant's ingest key named "first-app", unless it has an active one.

    ``created`` says which. ``raw_key`` is the key while it may still be shown: until
    its first span arrives or 24 hours after it was made, never in a read-only demo.
    """
    _no_store(response)
    key, created = await ensure_first_app_key(keep_copy=_may_see_raw_key())
    data = _with_endpoint(key, request).model_dump()
    return {"data": {**data, "created": created}, "error": None}


@router.get("/first-app-key")
async def get_first_app_key(
    request: Request,
    response: Response,
    _admin: UserResponse = Depends(require_role(Role.ADMIN)),
) -> dict:
    """The tenant's first-app key, with ``raw_key`` while it may still be shown; 404 when there's none."""
    _no_store(response)
    key = await first_app_key(reveal=_may_see_raw_key())
    if key is None:
        raise HTTPException(status_code=404, detail="No first-app key yet; POST /api/onboarding/first-app-key makes it")
    return {"data": _with_endpoint(key, request).model_dump(), "error": None}


def _with_endpoint(key: FirstAppKey, request: Request) -> FirstAppKey:
    if not _may_see_raw_key():
        key = key.model_copy(update={"raw_key": None, "revealable_until": None})
    return key.model_copy(update={"otlp_endpoint": otlp_endpoint(request)})


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


async def _recent_spans(tenant_id: str, now: datetime) -> dict | None:
    """Spans per second, services sending and the newest span over RECENT; None when the store can't say.

    One ``operation_activity`` read (minute rollups on ClickHouse) from the start of
    the minute RECENT ago, so the rate divides by the time that actually covers.
    """
    since = floor_to(now - RECENT, MINUTE)
    try:
        activity = await telemetry_store.operation_activity(tenant_id, since, prefixes=())
    except (TelemetryStoreUnavailableError, TelemetryQueryLimitError):
        logger.warning("Telemetry store unavailable for the onboarding checklist", exc_info=True)
        return None
    per_service: dict[str, float] = {}
    newest: datetime | None = None
    for key, entry in activity.items():
        if entry.span_count <= 0:
            continue
        per_service[key.service_name] = per_service.get(key.service_name, 0.0) + entry.span_count
        newest = entry.last_seen if newest is None else max(newest, entry.last_seen)
    seconds = max((now - since).total_seconds(), 1.0)
    return {
        "spans_per_second": round(sum(per_service.values()) / seconds, 2),
        "services_sending": sorted(per_service),
        "last_span_at": newest,
    }


@router.get("/verify-telemetry", tags=["onboarding"], response_model=None)
async def verify_telemetry(request: Request, user: UserResponse = Depends(get_current_user)) -> dict | JSONResponse:
    """The onboarding checklist, polled while the first-run screen is open.

    Checks: an ingest key someone made (not the demo's quickstart key, not revoked),
    telemetry received, services discovered, SLOs proposed. Then what's arriving:
    the first span (when ingest first saw one of the tenant's services) and the
    newest, spans per second and the services sending over the last 5 minutes.
    ``rejected_recent`` (ingest keys turned away, server-wide) is for platform admins
    only, and null for everyone else.

    A failed read is never an empty install:

        services or sightings unreadable ──▶ 503 telemetry_check_unavailable, nothing else
        ingest keys unreadable ────────────▶ api_key_created null, "keys" in ``unreadable``
        SLOs or proposals unreadable ──────▶ slos_proposed, pending_proposals and slo_count
                                             null, "slos" in ``unreadable``
        either of those ───────────────────▶ all_steps_complete null, unless a step that
                                             was read is unfinished (then false)
    """
    tenant_id = get_tenant_id()
    now = datetime.now(timezone.utc)

    try:
        services = await storage.list_services(limit=10)
        services_count = await storage.count_services()
        sightings = await storage.service_sightings()
    except Exception:
        logger.warning("Services unreadable for the onboarding checklist", exc_info=True)
        return JSONResponse(status_code=503, content={
            "data": None,
            "error": {"code": "telemetry_check_unavailable", "message": CHECK_UNAVAILABLE},
            "detail": CHECK_UNAVAILABLE,
        })
    service_names = [s.name for s in services]
    services_discovered = services_count > 0

    unreadable: list[str] = []
    api_key_created: bool | None = None
    try:
        keys = await storage.list_ingest_keys()
        api_key_created = any(not key_is_revoked(k, now) and not is_quickstart_key(k) for k in keys)
    except Exception:
        logger.warning("Ingest keys unreadable for the onboarding checklist", exc_info=True)
        unreadable.append("keys")

    # Ingestion totals (server-wide counters)
    stats = await ingest_stats.get_stats()
    spans_total = stats.get("spans", {}).get("total", 0)
    metrics_total = stats.get("metrics", {}).get("total", 0)
    logs_total = stats.get("logs", {}).get("total", 0)
    telemetry_received = (spans_total + metrics_total + logs_total) > 0

    slos_proposed: bool | None = None
    pending_proposals: int | None = None
    slo_count: int | None = None
    budgets_warming_until: datetime | None = None
    try:
        proposals_total = await storage.count_slo_proposals()
        pending = await storage.count_slo_proposals(status="pending")
        slos = await storage.count_slos()
        budgets = await storage.get_all_slo_budgets()
        slos_proposed, pending_proposals, slo_count = proposals_total > 0, pending, slos
        # When the last SLO budget stops warming up: zones and warnings start then.
        budgets_warming_until = max(
            (b.warming_up_until for b in budgets.values() if b.has_data and b.warming_up and b.warming_up_until),
            default=None,
        )
    except Exception:
        logger.warning("SLOs unreadable for the onboarding checklist", exc_info=True)
        unreadable.append("slos")

    recent = await _recent_spans(tenant_id, now)
    last_span_at = (recent and recent["last_span_at"]) or sightings.last_seen

    rejected_recent = None
    if user.role == Role.ADMIN and user.tenant_id == PLATFORM_TENANT:
        rejected_recent = await rejected_keys.recent()

    endpoint = otlp_endpoint(request)

    # None: unread. One step read and unfinished settles it; otherwise an unread one leaves it open.
    slo_step = None if slos_proposed is None else slos_proposed or slo_count > 0
    steps = [api_key_created, telemetry_received, services_discovered, slo_step]
    all_steps_complete = False if False in steps else None if None in steps else True

    return {
        "data": {
            "checklist": {
                "api_key_created": api_key_created,
                "telemetry_received": telemetry_received,
                "services_discovered": services_discovered,
                "slos_proposed": slos_proposed,
            },
            "services_count": services_count,
            "service_names": service_names,
            "ingestion": {
                "spans_total": spans_total,
                "metrics_total": metrics_total,
                "logs_total": logs_total,
            },
            "all_steps_complete": all_steps_complete,
            "tenant_id": tenant_id,
            "otlp_endpoint": endpoint,
            "otlp_network": otlp_network(endpoint),
            "first_span_at": _iso(sightings.first_seen),
            "first_span_service": sightings.first_service if sightings.first_seen else None,
            "last_span_at": _iso(last_span_at),
            "spans_per_second": recent["spans_per_second"] if recent else None,
            "services_sending": recent["services_sending"] if recent else None,
            "services_found": services_count,
            "pending_proposals": pending_proposals,
            "slo_count": slo_count,
            "budgets_warming_until": _iso(budgets_warming_until),
            "rejected_recent": rejected_recent,
            "unreadable": unreadable,
        },
        "error": None,
    }
