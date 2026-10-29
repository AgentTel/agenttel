"""Deploys: reported through the API, or noticed at ingest (#219).

    POST /api/deployments ─────────────────────────────▶ record_deployment()     source "api"
        (a version ingest noticed within ATTACH_WINDOW, no other version deployed between:
         that deploy becomes the posted one)
    ingest: a span's resource service.version ─────────▶ deploy_tracker.observe() source "detected"
    ingest: an AgentTel deploy log (agenttel.deployment.info) ─▶ observe()        source "log"
        │ each deploy recorded in the deployments table
        ▼
    deploy.detected {service, version, previous_version, environment, timestamp}
        ──▶ ingest_events ──▶ the agents (the Error Budget agent's deploy correlation)

What ingest counts as a deploy:
- A service's first version is not one: there's nothing it changed from. Nor is
  any version a process sees in its first BASELINE_WINDOW of a service with no
  deploy recorded: a process that starts mid-rollout sees old and new replicas in
  either order, and can't tell which one is the deploy.
- After that, a version the service hasn't run before is one, recorded once. Old
  and new replicas both serve during a rolling deploy, so spans alternate versions
  until it finishes; a rollback to a version the service already ran (one a deploy
  names, deployed or replaced) isn't recorded again (a pipeline can post it).
- The versions each service has run are cached per process and seeded from the
  table, so a restart doesn't record a deploy again; the table settles several
  ingest processes noticing the same change.
"""

from __future__ import annotations

import logging
import time
from collections import OrderedDict
from collections.abc import Mapping
from datetime import datetime, timedelta

from ulid import ULID

from agenttel_server.models.deployment import Deployment, DeploymentSource
from agenttel_server.models.events import AgentEvent, EventType
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.storage import storage
from agenttel_server.platform.telemetry.ingest_events import ingest_events

logger = logging.getLogger(__name__)

# Services whose versions one process remembers (least recently seen forgotten first),
# and versions remembered per service.
TRACKED_SERVICES = 50_000
VERSIONS_PER_SERVICE = 256

# For a service with no deploy recorded: how long from a process's first sight of it
# every version the process sees is where the service starts, not a deploy.
BASELINE_WINDOW = timedelta(minutes=10)

# A posted deploy of a version ingest noticed within this long of it is that deploy.
ATTACH_WINDOW = timedelta(hours=24)

# OTel resource attributes naming the environment: the current name, then the older one.
ENVIRONMENT_KEYS = ("deployment.environment.name", "deployment.environment")


def environment_of(resource: Mapping[str, object]) -> str | None:
    """The deployment environment an OTel resource names, if any."""
    for key in ENVIRONMENT_KEYS:
        value = resource.get(key)
        if value not in (None, ""):
            return str(value)
    return None


def _monotonic() -> float:
    """The clock the baseline window runs on (tests move it)."""
    return time.monotonic()


async def announce(deployment: Deployment, tenant_id: str) -> None:
    """Tell the agents about a recorded deploy (best effort, like every ingest event)."""
    await ingest_events.publish(AgentEvent(
        event_type=EventType.DEPLOY_DETECTED,
        source_agent="deployments",
        data={
            # service, version and timestamp are what the agents correlate on.
            "service": deployment.service,
            "version": deployment.version,
            "timestamp": deployment.deployed_at.isoformat(),
            "previous_version": deployment.previous_version,
            "environment": deployment.environment or "",
            "deployment_id": deployment.id,
            "source": deployment.source.value,
        },
        tenant_id=tenant_id,
    ))


async def record_deployment(
    service: str,
    version: str,
    deployed_at: datetime,
    *,
    environment: str | None = None,
) -> Deployment:
    """Record a deploy someone reported (source "api") for the current tenant, and announce it.

    A pipeline often posts after ingest noticed the new version: a deploy of it
    noticed within ATTACH_WINDOW of ``deployed_at``, with no deploy of another
    version between the two, is this one. The post takes it over (source "api", the
    earlier time, ``environment`` if it had none), and the agents, already told,
    aren't told again. Otherwise it's recorded every time, even for the version
    already running: a pipeline that redeploys a version says so, and a rollback to
    a version noticed before the deploy it undoes is a new deploy from the version in
    effect. Raises when Postgres can't take it.
    """
    tenant_id = get_tenant_id()
    posted = Deployment(
        id=str(ULID()), service=service, version=version, environment=environment,
        deployed_at=deployed_at, source=DeploymentSource.API,
    )
    noticed = await storage.attach_noticed_deployment(posted, within=ATTACH_WINDOW)
    if noticed is not None:
        deploy_tracker.deployed(tenant_id, noticed)
        return noticed
    deployment = await storage.record_deployment(posted)
    deploy_tracker.deployed(tenant_id, deployment)
    await announce(deployment, tenant_id)
    return deployment


class _Versions:
    """The version a service runs now and the versions it has run."""

    def __init__(
        self,
        current: str,
        known: set[str],
        *,
        deployed_at: datetime | None = None,
        baseline_until: float | None = None,
    ) -> None:
        self.current = current
        self.known: OrderedDict[str, None] = OrderedDict((v, None) for v in known)
        self.known[current] = None
        # When the latest deploy this process knows of was (None before one is recorded).
        self.deployed_at = deployed_at
        # Until then (the _monotonic clock), a version not seen before is part of the baseline.
        self.baseline_until = baseline_until

    def in_baseline(self) -> bool:
        return self.baseline_until is not None and _monotonic() < self.baseline_until

    def ran(self, version: str) -> None:
        """``version`` is one the service has run."""
        self.known[version] = None
        self.known.move_to_end(version)
        while len(self.known) > VERSIONS_PER_SERVICE:
            self.known.popitem(last=False)

    def moved_to(self, version: str, deployed_at: datetime | None = None) -> None:
        """The service runs ``version`` now; deployed at ``deployed_at``, when it was a deploy."""
        self.current = version
        self.ran(version)
        if deployed_at is not None and (self.deployed_at is None or deployed_at > self.deployed_at):
            self.deployed_at = deployed_at


class DeployTracker:
    """Notices a service running a version it hasn't run before."""

    def __init__(self) -> None:
        self._services: OrderedDict[tuple[str, str], _Versions] = OrderedDict()

    def _remember(self, key: tuple[str, str], versions: _Versions) -> _Versions:
        self._services[key] = versions
        self._services.move_to_end(key)
        while len(self._services) > TRACKED_SERVICES:
            self._services.popitem(last=False)
        return versions

    async def observe(
        self,
        service: str,
        version: str,
        *,
        at: datetime,
        environment: str | None,
        source: DeploymentSource,
    ) -> Deployment | None:
        """Ingest saw ``service`` running ``version`` at ``at`` (current tenant).

        Returns the deploy this recorded, if it did. Raises when Postgres can't
        answer; nothing is remembered then, so the next span tries again.
        """
        tenant_id = get_tenant_id()
        key = (tenant_id, service)
        versions = self._services.get(key)
        if versions is None:
            latest, known = await storage.deployment_versions(service)
            if latest is None:
                # No deploy recorded: what the service runs at first is where it starts.
                baseline_until = _monotonic() + BASELINE_WINDOW.total_seconds()
                self._remember(key, _Versions(version, set(), baseline_until=baseline_until))
                return None
            versions = self._remember(key, _Versions(latest.version, known, deployed_at=latest.deployed_at))
        else:
            self._services.move_to_end(key)
        if version in versions.known:
            return None
        if versions.in_baseline():
            versions.moved_to(version)  # another version the service started with
            return None
        deployment = await storage.record_new_version_deployment(Deployment(
            id=str(ULID()), service=service, version=version, previous_version=versions.current,
            environment=environment, deployed_at=at, source=source,
        ))
        versions.moved_to(version, at)
        if deployment is None:
            return None  # another process, or a pipeline, recorded this version already
        logger.info("Deploy of %s %s -> %s noticed (%s)", service, deployment.previous_version, version, source.value)
        await announce(deployment, tenant_id)
        return deployment

    def deployed(self, tenant_id: str, deployment: Deployment) -> None:
        """A deploy was recorded here (the API): its version is not news to ingest.

        It's what the service runs now unless a deploy this process knows of came
        after it: a pipeline backfilling an old deploy doesn't move the service back.
        """
        versions = self._services.get((tenant_id, deployment.service))
        if versions is None:
            return
        if versions.deployed_at is None or deployment.deployed_at >= versions.deployed_at:
            versions.moved_to(deployment.version, deployment.deployed_at)
        else:
            versions.ran(deployment.version)

    def forget(self) -> None:
        """Drop the cache, as after a restart (tests)."""
        self._services.clear()


deploy_tracker = DeployTracker()
