"""Process roles: what one process serves and runs.

    AGENTTEL_ROLE = ingest | api | worker | all, or a comma-separated list

    role     serves                                 runs
    ingest   /v1/*, /api/ingest/*, /health          the sketch flush
    api      the UI API (everything else), /health  nothing in the background
    worker   /health                                agents, derive and aggregate passes, retention,
                                                    the task queue, migrations (exactly one)
    all      everything                             everything; works without Redis

Split roles share sketches, ingest counters, cumulative metric streams, agent
events and rate limits through Redis, so they refuse to start without it.
"""

from __future__ import annotations

from dataclasses import dataclass

ROLE_NAMES = ("ingest", "api", "worker")


@dataclass(frozen=True)
class ProcessRoles:
    ingest: bool
    api: bool
    worker: bool

    @property
    def split(self) -> bool:
        """True unless this one process is all three roles."""
        return not (self.ingest and self.api and self.worker)

    @property
    def label(self) -> str:
        if not self.split:
            return "all"
        return ",".join(name for name in ROLE_NAMES if getattr(self, name))


def parse_roles(value: str) -> ProcessRoles:
    """``AGENTTEL_ROLE`` as roles. Raises ValueError for an empty or unknown role."""
    names = {part.strip().lower() for part in value.split(",") if part.strip()}
    if not names:
        raise ValueError("AGENTTEL_ROLE is empty; use ingest, api, worker or all")
    unknown = names - {*ROLE_NAMES, "all"}
    if unknown:
        raise ValueError(
            f"Unknown AGENTTEL_ROLE {', '.join(sorted(unknown))!s}; use ingest, api, worker or all",
        )
    if "all" in names:
        return ProcessRoles(ingest=True, api=True, worker=True)
    return ProcessRoles(**{name: name in names for name in ROLE_NAMES})


@dataclass(frozen=True)
class StartupPlan:
    """What a process does at startup, by role. ``main.lifespan`` follows it."""

    once_only: bool  # DDL, migrations, index builds, default tenant, quickstart key
    control_plane: bool  # auth, audit, LLM settings, agent registry (serving or running agents)
    run_agents: bool  # scheduler, task queue workers, event bridge
    background_passes: bool  # derive pass, sketch aggregate pass, retention
    sketch_flush: bool  # this process ingests, so it has sketches and usage counts to flush
    agent_events_local: bool  # ingest events go straight to this process's coordinator
    agent_events_from_bus: bool  # the worker reads ingest events other processes published
    warn_on_multiple_workers: bool  # each uvicorn worker would run every agent


class RedisRequiredError(RuntimeError):
    """Split roles started without Redis."""


def startup_plan(roles: ProcessRoles, *, redis_available: bool) -> StartupPlan:
    if roles.split and not redis_available:
        raise RedisRequiredError(
            f"AGENTTEL_ROLE={roles.label} splits roles across processes, which share sketches, "
            "ingest counters, agent events and rate limits through Redis. Set REDIS_URL to a "
            "reachable Redis, or run AGENTTEL_ROLE=all in a single process.",
        )
    return StartupPlan(
        once_only=roles.worker,
        control_plane=roles.api or roles.worker,
        run_agents=roles.worker,
        background_passes=roles.worker,
        sketch_flush=roles.ingest,
        agent_events_local=roles.worker,
        agent_events_from_bus=roles.worker and roles.split,
        warn_on_multiple_workers=roles.worker,
    )
