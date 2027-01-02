"""FastAPI application entry point."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import APIRouter, Depends, FastAPI, Response
from fastapi.middleware.cors import CORSMiddleware

from agenttel_server.agents.coordinator import coordinator
from agenttel_server.agents.custom import custom_agent_registry
from agenttel_server.agents.deadman import deadman_check
from agenttel_server.agents.event_bridge import event_bridge
from agenttel_server.agents.registry import agent_registry
from agenttel_server.agents.scheduler import agent_scheduler
from agenttel_server.api import (
    agents,
    approvals,
    audit,
    chat,
    demo,
    notifications,
    services,
    slos,
    topology,
)
from agenttel_server.api import settings as settings_api
from agenttel_server.api.admin import router as admin_router
from agenttel_server.api.auth import router as auth_router
from agenttel_server.api.benchmarks import router as benchmarks_router
from agenttel_server.api.data_sources import router as data_sources_router
from agenttel_server.api.deployments import router as deployments_router
from agenttel_server.api.diagnostics import router as diagnostics_router
from agenttel_server.api.digest import router as digest_router
from agenttel_server.api.error_budget import router as error_budget_router
from agenttel_server.api.feed import router as feed_router
from agenttel_server.api.health import router as health_router
from agenttel_server.api.ingest import router as ingest_router
from agenttel_server.api.ingest_logs import router as ingest_logs_router
from agenttel_server.api.ingest_metrics import router as ingest_metrics_router
from agenttel_server.api.ingest_stats import router as ingest_stats_router
from agenttel_server.api.llm_usage import llm_usage_v2_router
from agenttel_server.api.llm_usage import router as llm_usage_router
from agenttel_server.api.metrics import router as metrics_router
from agenttel_server.api.odd_input import RefuseOddRequest, register_odd_input_handlers
from agenttel_server.api.onboarding import router as onboarding_router
from agenttel_server.api.report import router as report_router
from agenttel_server.api.tasks import router as tasks_router
from agenttel_server.api.team import router as team_router
from agenttel_server.api.telemetry_errors import register_telemetry_error_handlers
from agenttel_server.api.tenants import router as tenants_router
from agenttel_server.api.traces import router as traces_router
from agenttel_server.auth.dependencies import get_current_user
from agenttel_server.auth.errors import register_auth_error_handlers
from agenttel_server.auth.storage import auth_storage
from agenttel_server.config import settings
from agenttel_server.core.audit import audit_logger
from agenttel_server.core.logging import setup_logging
from agenttel_server.core.task_handlers import register_builtin_handlers
from agenttel_server.core.task_queue import task_queue
from agenttel_server.data.storage import storage
from agenttel_server.middleware.correlation import CorrelationIdMiddleware
from agenttel_server.middleware.load_shedding import IngestLoadShedding
from agenttel_server.middleware.rate_limit_tenant import TenantRateLimitMiddleware
from agenttel_server.middleware.read_only_demo import ReadOnlyDemo
from agenttel_server.middleware.response_meta import ResponseMetaMiddleware
from agenttel_server.middleware.tenant import TenantContextMiddleware
from agenttel_server.platform import approval_delivery, prometheus, self_telemetry
from agenttel_server.platform.bus import create_bus
from agenttel_server.platform.destinations import warn_about_unusable_allowlist
from agenttel_server.platform.ingest_keys import ensure_quickstart_ingest_key, reveal_sweep_loop
from agenttel_server.platform.ingest_stats import ingest_stats
from agenttel_server.platform.llm.base import llm_configured
from agenttel_server.platform.notifications import notification_service, warn_about_unusable_senders
from agenttel_server.platform.redis_client import redis_client
from agenttel_server.platform.retention import retention_policy
from agenttel_server.platform.roles import (
    ProcessRoles,
    RedisRequiredError,
    StartupPlan,
    parse_roles,
    startup_plan,
)
from agenttel_server.platform.secrets_bootstrap import ensure_jwt_secret
from agenttel_server.platform.storage import create_storage
from agenttel_server.platform.telemetry.ingest_events import ingest_events
from agenttel_server.platform.telemetry_store import create_telemetry_store, telemetry_store
from agenttel_server.plugins import load_plugins, run_plugin_startup
from agenttel_server.ws.endpoint import router as ws_router
from agenttel_server.ws.transport import WebSocketTransportMiddleware

# Configure structured JSON logging before anything else
setup_logging(level=settings.log_level)

logger = logging.getLogger(__name__)

# Track application start time for uptime calculation
_start_time: float = time.monotonic()

# What this process serves and runs: AGENTTEL_ROLE.
process_roles = parse_roles(settings.agenttel_role)
if process_roles.worker:
    # Agent events raised at ingest in this process go straight to its agents.
    ingest_events.deliver_locally(coordinator.publish_event)


async def _no_schema(ddl: str) -> None:
    """Plugin DDL is the worker's; other roles start after it applied it."""


def log_llm_mode(plan: StartupPlan) -> None:
    """Say once, at INFO, whether the agents have an LLM, in the process that runs them.

    Without a key they run on their built-in rules, a supported mode, not a fault. Ingest and
    API-only processes run no agents and say nothing. A key the provider refuses is logged as a
    warning where it's used (``log_llm_fallback``).
    """
    if not plan.run_agents:
        return
    if llm_configured():
        logger.info("LLM provider '%s' configured (mode: llm)", settings.llm_provider)
    else:
        logger.info("No LLM key (LLM_API_KEY or Settings → LLM): the agents use their built-in rules")


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncGenerator[None, None]:
    """Startup and shutdown lifecycle."""
    global _start_time
    _start_time = time.monotonic()

    warn_about_unusable_allowlist()
    # AgentTel's own traces, when SELF_TELEMETRY_OTLP_ENDPOINT names where they go (platform/self_telemetry.py)
    self_telemetry.configure()

    # Startup — initialize Redis (optional for "all", required for split roles)
    redis_answered = await redis_client.initialize(settings.redis_url)
    try:
        plan = startup_plan(process_roles, redis_available=redis_answered)
    except RedisRequiredError:
        await redis_client.close()  # the process won't start: leave no pool open
        raise
    logger.info("Process roles: %s", process_roles.label)

    # Initialize PostgreSQL storage (only the worker applies the schema)
    active_storage = create_storage()
    await active_storage.initialize(schema=plan.once_only)
    storage.set_backend(active_storage)
    logger.info("Using PostgreSQL storage backend")

    # Telemetry store: spans, logs, metric points, the SLI series.
    active_telemetry_store = create_telemetry_store(active_storage, migrate=plan.once_only)
    await active_telemetry_store.initialize()
    telemetry_store.set_backend(active_telemetry_store)
    logger.info("Using %s telemetry store", active_telemetry_store.name)

    if plan.once_only:
        await active_storage.ensure_default_tenant()
        if settings.quickstart_ingest_key_file:
            await ensure_quickstart_ingest_key(settings.quickstart_ingest_key_file)

    if plan.control_plane:
        # Before anything signs tokens or decrypts the stored LLM key.
        await ensure_jwt_secret(storage.db)
        await auth_storage.initialize(storage.db)
        await audit_logger.initialize()
        await task_queue.initialize(storage.db)

        # Restore LLM killswitch state from DB
        from agenttel_server.platform.llm.killswitch import get_killswitch
        await get_killswitch().load_from_db(storage.db)

        # Restore LLM settings from DB (overrides env vars if DB has config)
        from agenttel_server.platform.llm.settings_store import get_settings_store
        await get_settings_store().load_from_db(storage.db)

        await warn_about_unusable_senders()

        from agenttel_server.agents.runtime import create_default_runtime, set_runtime
        runtime = create_default_runtime()
        set_runtime(runtime)
        # Plugin tables (worker only), then every agent (built-in and installed plugins):
        # the api role registers them to serve their state; only the worker runs them.
        await run_plugin_startup(runtime, active_storage.apply_schema if plan.once_only else _no_schema)
        custom_agent_registry.load_from_storage()
        if settings.agent_tools_enabled:  # two tools with one MCP name: refuse to start (agents/capabilities.py)
            from agenttel_server.agents.capabilities import check_mcp_names

            check_mcp_names([a for info in agent_registry.list_all() if (a := agent_registry.get(info.id))])
        # Agent memory: import the old JSON files once, then read every agent's keys.
        from agenttel_server.agents.memory import load_registered_memories
        await load_registered_memories()

    background: list[asyncio.Task] = []
    scheduler_task = None
    if plan.run_agents:
        register_builtin_handlers(task_queue)
        await task_queue.start()
        workers = os.environ.get("UVICORN_WORKERS", "1")
        if plan.warn_on_multiple_workers and workers.isdigit() and int(workers) > 1:
            logger.warning(
                "UVICORN_WORKERS=%s: each worker runs every agent, so agents act more than "
                "once per cycle. Use 1 worker until agent runs are queued.", workers,
            )
        scheduler_task = asyncio.create_task(agent_scheduler.run())
        # Its own task: a scheduler stuck in a cycle doesn't stop it (agents/deadman.py)
        background.append(asyncio.create_task(deadman_check.run()))
        # Start event bridge for durable event delivery (when reactive events enabled)
        if settings.reactive_events_enabled:
            await event_bridge.start()

    # Agent events raised at ingest: straight to the coordinator when this
    # process runs the agents (wired at import), else published on the bus.
    events_bus = None
    if not plan.agent_events_local:
        events_bus = create_bus()
        ingest_events.publish_to(events_bus)
    if plan.agent_events_from_bus:
        events_bus = create_bus()
        ingest_events.forward_from(events_bus, coordinator.publish_event)

    if plan.background_passes:
        background.append(asyncio.create_task(
            retention_policy.run_periodic(storage.db, settings.retention_interval_hours)
        ))
        # Derive pass: Postgres state built from telemetry, every 15 s.
        from agenttel_server.platform.telemetry.derive import derive_pass
        background.append(asyncio.create_task(derive_pass.run_loop()))
        # The first-app key's kept copy goes 24 h after it was made, if no span came first.
        background.append(asyncio.create_task(reveal_sweep_loop()))
        # Every 30 s, a request for approval still waiting on a person goes to whoever is owed it by then, and an
        # approved one whose run saved no outcome in time is marked unknown.
        background.append(asyncio.create_task(approval_delivery.sweep_loop()))

    # Streaming pipeline — feeds computed_latency_p99_ms from
    # in-memory DDSketches and computed_error_rate from error counters, via Redis:
    # ingest processes flush their sketches, the worker aggregates them.
    if plan.sketch_flush:
        # Ingest usage reaches Postgres in batches, not per request (platform/ingest_stats.py).
        background.append(asyncio.create_task(ingest_stats.usage_flush_loop()))
    if settings.slo_streaming_p99_enabled or settings.slo_streaming_error_rate_enabled:
        from agenttel_server.platform.telemetry.sketch_aggregator import sketch_aggregator
        if plan.sketch_flush:
            background.append(asyncio.create_task(sketch_aggregator.flush_loop()))
        if plan.background_passes:
            background.append(asyncio.create_task(sketch_aggregator.aggregate_loop()))

    # Reconnect to external MCP servers on startup
    if plan.control_plane and settings.mcp_enabled:
        from agenttel_server.mcp.startup import reconnect_external_mcp_servers
        await reconnect_external_mcp_servers()

    # Security warnings for production readiness
    if not settings.auth_enabled:
        logger.warning("AUTH DISABLED: All endpoints are publicly accessible. Set AUTH_ENABLED=true for production.")

    log_llm_mode(plan)

    logger.info(
        "AgentTel Platform started (%s) — %d built-in agents, %d custom agents",
        process_roles.label,
        len(agent_registry.list_all()) - custom_agent_registry.agent_count,
        custom_agent_registry.agent_count,
    )

    yield

    # Shutdown — drain in-flight requests
    drain_seconds = settings.shutdown_drain_seconds
    logger.info("Shutting down: draining in-flight requests (%ds)", drain_seconds)
    await asyncio.sleep(drain_seconds)

    await event_bridge.stop()
    agent_scheduler.stop()
    for task in background:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task

    async def stop_scheduler() -> None:
        if scheduler_task is None:
            return
        try:
            await asyncio.wait_for(scheduler_task, timeout=5.0)
        except (asyncio.TimeoutError, asyncio.CancelledError):
            scheduler_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await scheduler_task

    async def stop_bus() -> None:
        if events_bus is not None and hasattr(events_bus, "stop"):
            await events_bus.stop()

    # Side by side: the bus lets a running handler finish (up to 2 s) while the scheduler's
    # cycle ends (up to 5 s), inside compose's 20 s with the drain and the sends.
    await asyncio.gather(stop_scheduler(), stop_bus())
    if plan.run_agents:
        await task_queue.stop()
    if plan.sketch_flush:
        await ingest_stats.flush_usage()
    await notification_service.stop_background_sends()
    self_telemetry.shutdown()
    await telemetry_store.close()
    await storage.close()
    await redis_client.close()
    prometheus.process_exited()
    logger.info("AgentTel Platform stopped")


app = FastAPI(
    title="AgentTel API",
    description=(
        "AI-powered observability platform with autonomous agents for service "
        "reliability management. Provides service discovery, SLO tracking, "
        "human-in-the-loop approval workflows, and an "
        "AI chat assistant — all driven by real-time telemetry ingestion."
    ),
    version="0.1.0",
    lifespan=lifespan,
    openapi_tags=[
        {"name": "admin", "description": "Platform administration and tenant management"},
        {"name": "auth", "description": "Authentication and authorization"},
        {"name": "tenants", "description": "Tenant management for multi-tenancy"},
        {"name": "services", "description": "Service discovery and health monitoring"},
        {"name": "slos", "description": "SLO definitions, budgets, and proposals"},
        {"name": "agents", "description": "AI agent management and scheduling"},
        {"name": "approvals", "description": "Human-in-the-loop approval workflow"},
        {"name": "audit", "description": "Agent action audit trail"},
        {"name": "notifications", "description": "Notification channels and history"},
        {"name": "metrics", "description": "Time-series metrics and aggregation"},
        {"name": "health", "description": "Service health scoring"},
        {"name": "tasks", "description": "Background task queue management"},
        {"name": "chat", "description": "AI-powered chat assistant"},
        {"name": "benchmarks", "description": "SRE industry benchmarks for SLO targets"},
        {"name": "demo", "description": "Demo data seeding and failure injection"},
        {"name": "ingest", "description": "Telemetry span ingestion"},
        {"name": "otlp", "description": "OpenTelemetry Protocol trace receiver"},
        {"name": "data-sources", "description": "Ingestion API key management"},
    ],
    contact={"name": "AgentTel", "url": "https://github.com/AgentTel/agenttel"},
    license_info={"name": "Apache 2.0", "url": "https://www.apache.org/licenses/LICENSE-2.0"},
)
register_telemetry_error_handlers(app)
register_auth_error_handlers(app)
register_odd_input_handlers(app)

# Middleware — order matters: outermost first
# Starlette wraps the last-added middleware outermost, so load shedding sits
# inside CORS (a shed browser request still gets CORS headers) and before routing.
app.add_middleware(IngestLoadShedding)
# READ_ONLY_DEMO refuses changes here, inside CORS and the rate limit, before any route.
app.add_middleware(ReadOnlyDemo)
# Inside CORS too, so a browser sees the 422 and not a network error.
app.add_middleware(RefuseOddRequest)
cors_origins = settings.cors_allowed_origins.split(",")
if settings.frontend_url and settings.frontend_url not in cors_origins:
    cors_origins.append(settings.frontend_url)
app.add_middleware(
    CORSMiddleware,
    allow_origins=cors_origins,
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=["Authorization", "Content-Type", "X-AgentTel-API-Key", "traceparent", "tracestate"],
    expose_headers=["X-Request-ID", "X-Total-Count", "traceparent", "tracestate"],
)
app.add_middleware(TenantContextMiddleware)
app.add_middleware(TenantRateLimitMiddleware)
app.add_middleware(ResponseMetaMiddleware)
app.add_middleware(CorrelationIdMiddleware)
# Outermost, so it sees the server's own send (ws/transport.py). It only reads a websocket's scope.
app.add_middleware(WebSocketTransportMiddleware)

# Tenant-scoped routes — require auth and set tenant context
_auth_deps = [Depends(get_current_user)]


def include_mcp_routes(target: FastAPI) -> None:
    """MCP protocol endpoints, behind the same login as every other API.

    tools/call can create SLOs and freeze deploys, and registering an external
    server makes the backend connect to its URL.
    """
    from agenttel_server.api.mcp_servers import router as mcp_servers_router
    from agenttel_server.mcp.router import router as mcp_router

    target.include_router(mcp_router, dependencies=_auth_deps)
    target.include_router(mcp_servers_router, dependencies=_auth_deps)


def mount_api_routes(target: FastAPI) -> None:
    """The UI API: every route except ingest (the api role)."""
    target.include_router(admin_router, prefix="/api/admin", tags=["admin"])
    target.include_router(auth_router, prefix="/api/auth", tags=["auth"])
    target.include_router(tenants_router, prefix="/api/tenants", tags=["tenants"])
    target.include_router(agents.router, prefix="/api/agents", tags=["agents"], dependencies=_auth_deps)
    target.include_router(services.router, prefix="/api/services", tags=["services"], dependencies=_auth_deps)
    target.include_router(slos.router, prefix="/api/slos", tags=["slos"], dependencies=_auth_deps)
    target.include_router(approvals.router, prefix="/api/approvals", tags=["approvals"], dependencies=_auth_deps)
    target.include_router(audit.router, prefix="/api/audit", tags=["audit"], dependencies=_auth_deps)
    target.include_router(topology.router, prefix="/api/topology", tags=["topology"], dependencies=_auth_deps)
    target.include_router(chat.router, prefix="/api/chat", tags=["chat"], dependencies=_auth_deps)
    if settings.demo_endpoints_enabled and settings.environment != "production":
        target.include_router(demo.router, prefix="/api/demo", tags=["demo"], dependencies=_auth_deps)
    target.include_router(notifications.router, prefix="/api/notifications", tags=["notifications"], dependencies=_auth_deps)
    # /health (public, for probes) is separate; these return service details.
    target.include_router(health_router, prefix="/api/health", tags=["health"], dependencies=_auth_deps)
    target.include_router(metrics_router, prefix="/api/metrics", tags=["metrics"], dependencies=_auth_deps)
    target.include_router(tasks_router, prefix="/api/tasks", tags=["tasks"], dependencies=_auth_deps)
    target.include_router(team_router, prefix="/api/team", tags=["team"], dependencies=_auth_deps)
    target.include_router(benchmarks_router, prefix="/api/benchmarks", tags=["benchmarks"], dependencies=_auth_deps)
    target.include_router(settings_api.router, prefix="/api/settings", tags=["settings"], dependencies=_auth_deps)
    target.include_router(traces_router, dependencies=_auth_deps)
    target.include_router(llm_usage_router, dependencies=_auth_deps)
    target.include_router(llm_usage_v2_router, dependencies=_auth_deps)
    target.include_router(data_sources_router, dependencies=_auth_deps)
    target.include_router(ingest_stats_router, dependencies=_auth_deps)
    target.include_router(onboarding_router, prefix="/api/onboarding", tags=["onboarding"], dependencies=_auth_deps)
    target.include_router(diagnostics_router, prefix="/api/diagnostics", tags=["diagnostics"], dependencies=_auth_deps)
    target.include_router(feed_router, prefix="/api/feed", tags=["feed"], dependencies=_auth_deps)
    target.include_router(report_router, prefix="/api/report", tags=["report"], dependencies=_auth_deps)
    # Each route authenticates itself: a pipeline may record a deploy with its ingest key.
    target.include_router(deployments_router, prefix="/api/deployments", tags=["deployments"])
    target.include_router(digest_router, prefix="/api/digest", tags=["digest"], dependencies=_auth_deps)
    target.include_router(error_budget_router, dependencies=_auth_deps)
    target.include_router(ws_router)
    # MCP protocol endpoints (gated by feature flag)
    if settings.mcp_enabled:
        include_mcp_routes(target)


def mount_ingest_routes(target: FastAPI) -> None:
    """OTLP and span ingest (the ingest role): authenticated by ingest key, not login."""
    target.include_router(ingest_router)
    target.include_router(ingest_metrics_router)
    target.include_router(ingest_logs_router)


probe_router = APIRouter()


def mount_routes(target: FastAPI, roles: ProcessRoles) -> None:
    """Each role's routes; the health probes on every role."""
    if roles.api:
        mount_api_routes(target)
    if roles.ingest:
        mount_ingest_routes(target)
    # Plugins: built-in agents, then installed packages (entry point group "agenttel.plugins").
    # Their routes are mounted after the core's and use the same auth unless they opt out.
    # A worker without the api role needs their agents, not their routes.
    if roles.api or roles.worker:
        load_plugins(target if roles.api else FastAPI(), auth_deps=_auth_deps)
    target.include_router(probe_router)


async def _database_answers() -> bool:
    try:
        async with storage.db.execute("SELECT 1") as cur:
            row = await cur.fetchone()
            return row is not None and row[0] == 1
    except Exception:
        return False


@probe_router.get(
    "/health",
    tags=["health"],
    summary="Platform health check",
    description="Returns basic status. Use /api/health/detail (auth required) for full diagnostics.",
    response_model=dict,
)
async def health() -> dict:
    """Health: tell a person. 503 when the database or a configured Redis doesn't answer (Redis
    within 1 s), so an uptime check alerts; it doesn't say which. Minimal, with no internal details.
    """
    from fastapi.responses import JSONResponse

    db_ok, redis_answers = await asyncio.gather(_database_answers(), redis_client.answering())
    healthy = db_ok and redis_answers is not False

    from agenttel_server.platform.llm.base import llm_configured
    from agenttel_server.platform.llm.killswitch import get_killswitch

    # status() has no side effects; is_disabled would consume the cooldown probe.
    if not llm_configured():
        llm_state = "not_configured"
    elif get_killswitch().status()["disabled"]:
        llm_state = "disabled"
    else:
        llm_state = "ok"

    uptime = time.monotonic() - _start_time
    body = {
        "status": "ok" if healthy else "degraded",
        "llm": llm_state,
        "uptime_seconds": round(uptime, 2),
    }
    if not healthy:
        return JSONResponse(status_code=503, content=body)
    return body


# 200 while the process serves requests, whatever its stores say: restarting for a database or
# Redis outage wouldn't end it (split roles won't even start without Redis), so the image's
# HEALTHCHECK uses this one.
@probe_router.get("/health/live", tags=["health"])
async def health_live() -> dict:
    """Liveness: restart me."""
    return {"status": "ok"}


# 503 only when the database doesn't answer, so load balancers and orchestrators route around an
# instance that can't serve. Redis is reported but not required: requests are served while it's down.
@probe_router.get("/health/ready", tags=["health"])
async def health_ready() -> dict:
    """Readiness: send me traffic."""
    from fastapi.responses import JSONResponse

    db_ok, redis_answers = await asyncio.gather(_database_answers(), redis_client.answering())
    redis_ok = redis_answers is True

    ready = db_ok  # DB is required; Redis is reported, not required
    body = {
        "status": "ready" if ready else "not_ready",
        "database": "connected" if db_ok else "unavailable",
        "redis": "connected" if redis_ok else "unavailable",
        "storage_backend": settings.storage_backend,
        "scheduler_running": agent_scheduler.is_running,
    }

    if not ready:
        return JSONResponse(status_code=503, content=body)
    return body


@probe_router.get("/metrics", include_in_schema=False)
async def metrics() -> Response:
    """Prometheus metrics for this process (platform/prometheus.py).

    Not routed by a reverse proxy. Compose binds the port to loopback; the containers that
    join its agenttel-otlp network reach ingest's too.
    """
    content, media_type = prometheus.render()
    return Response(content=content, media_type=media_type)


mount_routes(app, process_roles)
