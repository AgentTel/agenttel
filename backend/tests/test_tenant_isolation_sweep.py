"""Tenant isolation across the whole API.

    tenant A: one of everything, each carrying a unique marker
    tenant B: GET every route in the OpenAPI spec, with A's ids in the path
        ──▶ A's marker must not appear in any response

A new GET route is swept automatically, a plugin's as the core's. A route whose
path parameter has no seeded value is skipped and listed in UNSEEDED_PARAMS, so
a skip is a decision someone made, not an accident. One that raises, or answers
5xx (but 501, not built yet), is an error named by its path: it answered nothing,
so nothing says what it would show.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

import pytest

from agenttel_server.agents.registry import agent_registry
from agenttel_server.data.storage import storage
from agenttel_server.main import app
from agenttel_server.models.approval import ApprovalRequest
from agenttel_server.models.audit import AuditEntry
from agenttel_server.models.deployment import Deployment, DeploymentSource
from agenttel_server.models.incident import Incident, IncidentEvent, Severity
from agenttel_server.models.notification import NotificationChannel, NotificationRecord
from agenttel_server.models.service import Operation, Service
from agenttel_server.models.slo import (
    CorrectionWindow,
    SloBudget,
    SloDefinition,
    SloProposal,
    SloType,
)
from agenttel_server.platform.context import set_tenant_id

# Path parameters the sweep has no tenant-A value for. Each is either not
# tenant data or is covered elsewhere.
UNSEEDED_PARAMS = {
    "conversation_id",  # no core route has one; a route that adds it tests its own scoping
    "insight_id", "plan_id", "record_id", "action_id",  # ids from in-memory agent state
    "trace_id", "span_id",  # telemetry store reads, tenant-scoped by the store contract tests
}


async def _seed_tenant_a(tenant: str, mark: str) -> dict[str, str]:
    """One of each kind of tenant data, named with ``mark``; returns path values."""
    set_tenant_id(tenant)
    now = datetime.now(timezone.utc)
    # Names that go into paths don't carry the marker: routes echo their path
    # back ("service x not found"), which isn't a leak.
    suffix = uuid.uuid4().hex[:8]
    service, operation = f"svc{suffix}", f"GET /op{suffix}"
    await storage.save_service(Service(
        name=service, tier="critical", first_seen=now, last_seen=now, metadata={"owner": mark},
    ))
    await storage.save_operation(Operation(name=operation, service_name=service, last_seen=now))
    await storage.record_metrics(service, operation, {"error_rate": 0.01, "latency_p99_ms": 120.0, "throughput_rpm": 60.0})

    slo = SloDefinition(
        id=str(uuid.uuid4()), name=f"{mark}-slo", service_name=service, operation_name=operation,
        slo_type=SloType.AVAILABILITY, target=0.999,
    )
    await storage.save_slo(slo)
    await storage.save_slo_budget(SloBudget(slo_id=slo.id, budget_remaining=0.5, burn_rate=1.0))
    proposal_id = str(uuid.uuid4())
    await storage.save_slo_proposal(SloProposal(
        id=proposal_id, agent_id="slo-agent", service_name=service, operation_name=operation,
        slo_type=SloType.LATENCY, proposed_target=250.0, reasoning=f"{mark} proposal",
        observed_baseline=120.0, headroom_pct=20.0,
    ))
    window_id = str(uuid.uuid4())
    await storage.create_correction_window(CorrectionWindow(
        id=window_id, slo_id=slo.id, start=now - timedelta(hours=2), end=now - timedelta(hours=1),
        reason=f"{mark} maintenance", created_by="ops",
    ))
    approval_id = str(uuid.uuid4())
    await storage.save_approval(ApprovalRequest(
        id=approval_id, agent_id="error-budget-agent", action_id=str(uuid.uuid4()),
        action_type="enforce_deployment_freeze", description=f"{mark} freeze", reasoning=f"{mark} burning",
    ))
    await storage.start_deploy_freeze(service, reason=f"{mark} release train", started_by="ops")
    await storage.record_deployment(Deployment(
        id=str(uuid.uuid4()), service=service, version=f"{mark}-v2", environment=mark,
        deployed_at=now - timedelta(hours=1), source=DeploymentSource.API,
    ))
    incident = Incident(
        id=str(uuid.uuid4()), title=f"{mark} outage", severity=Severity.HIGH, service_name=service,
    )
    await storage.save_incident(incident)
    channel = NotificationChannel(id=str(uuid.uuid4()), name=f"{mark}-channel", channel_type="webhook", config={"url": "https://example.com"})
    await storage.save_channel(channel)
    await storage.save_notification(NotificationRecord(
        id=str(uuid.uuid4()), channel_type="in_app", recipient="ops", subject=f"{mark} alert", body=mark, status="sent",
    ))
    await storage.save_audit_entry(AuditEntry(
        id=str(uuid.uuid4()), agent_id="slo-agent", action_type="propose_slo",
        description=f"{mark} audited", status="executed",
    ))
    rule_id = str(uuid.uuid4())
    await storage.save_alert_rule({
        "id": rule_id, "service_name": service, "operation_name": operation, "metric_name": "error_rate",
        "threshold": 0.05, "created_by": f"{mark}-rule",
    })
    key_id = str(uuid.uuid4())
    await storage.save_ingest_key(
        key_id=key_id, name=f"{mark}-key", key_hash=uuid.uuid4().hex, key_prefix="atk_",
        client_name=f"{mark}-client", environment="test", rate_limit_rpm=100,
        created_at=now.isoformat(), tenant_id=tenant,
    )
    from agenttel_server.auth.models import Role, UserCreate
    from agenttel_server.auth.storage import auth_storage

    await auth_storage.initialize(storage.db)
    from agenttel_server.platform.task_queue import task_queue

    await task_queue.initialize(storage.db)
    task = await task_queue.submit("report_generation", {"note": f"{mark} task"})
    await auth_storage.create_user(UserCreate(
        username=f"{mark}user", password="a-test-password-1", email=f"{mark}@test.local",
        role=Role.VIEWER, tenant_id=tenant,
    ))
    return {
        "slo_id": slo.id, "service": service, "service_name": service, "source": service, "target": service,
        "operation_name": operation, "incident_id": incident.id, "channel_id": channel.id,
        "rule_id": rule_id, "key_id": key_id, "agent_id": "slo-agent", "tenant_id": tenant,
        "task_id": task.id, "window_id": window_id, "approval_id": approval_id, "proposal_id": proposal_id,
    }


def _clear_rate_limits() -> None:
    """Empty every rate limiter's buckets: ~170 requests in a few seconds would
    otherwise get 429s, and a 429 hides whatever the route would have returned."""
    from agenttel_server.middleware.rate_limit import RateLimitMiddleware

    obj = app.middleware_stack
    while obj is not None:
        if isinstance(obj, RateLimitMiddleware):
            obj._buckets.clear()
        obj = getattr(obj, "app", None)


def get_routes() -> list[str]:
    return sorted(path for path, ops in app.openapi()["paths"].items() if "get" in ops)


@dataclass
class Sweep:
    """What tenant B's requests found: tenant A's data, routes that raised or answered 5xx, and how many answered."""

    leaks: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    swept: int = 0


async def sweep(client, paths: Iterable[str], values: Mapping[str, str], mark: str, agent_ids: Iterable[str]) -> Sweep:
    """GET each path as the client's tenant, with tenant A's ``values`` in it, looking for A's ``mark``."""
    found = Sweep()
    agent_ids = list(agent_ids)
    for path in paths:
        params = re.findall(r"{([^}]+)}", path)
        if any(p in UNSEEDED_PARAMS for p in params):
            continue
        missing = [p for p in params if p not in values]
        assert not missing, f"{path}: no seeded value for {missing}; seed one or add it to UNSEEDED_PARAMS"
        # Agent routes run for every agent: each builds its own view of tenant data.
        for agent_id in (agent_ids if "agent_id" in params else [values["agent_id"]]):
            url = re.sub(r"{([^}]+)}", lambda m, aid=agent_id: aid if m.group(1) == "agent_id" else values[m.group(1)], path)
            _clear_rate_limits()
            try:
                resp = await client.get(url)
            except Exception as exc:
                found.errors.append(f"GET {url}: {type(exc).__name__}")
                continue
            assert resp.status_code != 429, f"GET {url} was rate limited, so the sweep can't see its data"
            if mark in resp.text:
                found.leaks.append(f"{resp.status_code} GET {url}")
            # One that failed without raising is no more an answer than one that raised. A 501 says the
            # route isn't built yet, which is an answer.
            if resp.status_code >= 500 and resp.status_code != 501:
                found.errors.append(f"GET {url}: {resp.status_code}")
            else:
                found.swept += 1
    return found


async def test_no_get_route_shows_another_tenants_data(client, isolated_test_tenant, all_agents):
    tenant_a, mark = f"test_{uuid.uuid4().hex[:8]}", f"isomark{uuid.uuid4().hex[:10]}"
    values = await _seed_tenant_a(tenant_a, mark)
    # What a cycle leaves in memory, not the database: one agent runs every tenant's cycles.
    set_tenant_id(tenant_a)
    for agent_id in all_agents:
        agent_registry.get(agent_id)._emit_log("info", f"{mark} from tenant A's cycle")
    set_tenant_id(isolated_test_tenant)  # tenant B: the client's tenant

    found = await sweep(client, get_routes(), values, mark, all_agents)

    assert found.swept > 80  # the sweep really ran over the API (more with installed plugins)
    assert {"slo-agent", "error-budget-agent"} <= set(all_agents)
    assert found.leaks == [], "tenant A's data reached tenant B:\n" + "\n".join(found.leaks)
    assert found.errors == [], "a route raised or answered 5xx:\n" + "\n".join(found.errors)


@pytest.mark.parametrize(("method", "path", "body"), [
    ("DELETE", "/api/tasks/{task_id}", None),
    ("PATCH", "/api/slos/{slo_id}", {"target": 0.99, "reason": "cross-tenant edit"}),
    ("DELETE", "/api/slos/{slo_id}", None),
    ("POST", "/api/slos/{slo_id}/correction-windows", None),
    ("DELETE", "/api/slos/{slo_id}/correction-windows/{window_id}", None),
    ("POST", "/api/error-budget/services/{service}/unfreeze", {}),
])
async def test_writes_cant_reach_another_tenants_data(client, isolated_test_tenant, method, path, body):
    tenant_a, mark = f"test_{uuid.uuid4().hex[:8]}", f"isomark{uuid.uuid4().hex[:10]}"
    values = await _seed_tenant_a(tenant_a, mark)
    set_tenant_id(isolated_test_tenant)
    if body is None and method != "DELETE":
        now = datetime.now(timezone.utc)
        body = {"start": (now - timedelta(hours=1)).isoformat(), "end": now.isoformat(), "reason": "cross-tenant"}

    await client.request(method, re.sub(r"{([^}]+)}", lambda m: values[m.group(1)], path), json=body)

    from agenttel_server.platform.task_queue import TaskStatus, task_queue

    set_tenant_id(tenant_a)
    slo = await storage.get_slo(values["slo_id"])
    assert slo.target == 0.999
    assert [w.reason for w in await storage.list_correction_windows(values["slo_id"])] == [f"{mark} maintenance"]
    assert await storage.get_active_deploy_freeze(values["service"]) is not None
    assert (await task_queue.get_task(values["task_id"])).status == TaskStatus.PENDING
    set_tenant_id(isolated_test_tenant)


# Storage writes that name a record by id and have no route of their own. Each runs
# as tenant B with tenant A's id: it must write nothing and say so.
_STORAGE_WRITES_BY_ID = {
    "append_incident_event": lambda values: storage.append_incident_event(
        values["incident_id"],
        IncidentEvent(
            timestamp=datetime.now(timezone.utc), source="system", event_type="note",
            description="cross-tenant row",
        ),
    ),
    "update_incident_state": lambda values: storage.update_incident_state(
        values["incident_id"], expected_status="active", status="resolved",
        resolved_at=datetime.now(timezone.utc),
    ),
}


@pytest.mark.parametrize("method", sorted(_STORAGE_WRITES_BY_ID))
async def test_storage_writes_cant_reach_another_tenants_data(isolated_test_tenant, method):
    tenant_a, mark = f"test_{uuid.uuid4().hex[:8]}", f"isomark{uuid.uuid4().hex[:10]}"
    values = await _seed_tenant_a(tenant_a, mark)
    set_tenant_id(isolated_test_tenant)

    assert await _STORAGE_WRITES_BY_ID[method](values) is False

    set_tenant_id(tenant_a)
    incident = await storage.get_incident(values["incident_id"])
    assert (incident.status, incident.resolved_at, incident.timeline) == ("active", None, [])
    set_tenant_id(isolated_test_tenant)


# Storage saves that upsert a row by its id. Each runs as tenant B with the id of tenant A's row and
# B's own contents: it must raise, and A's row must keep A's marker.
_STORAGE_SAVES_BY_ID = {
    "save_channel": lambda values: storage.save_channel(NotificationChannel(
        id=values["channel_id"], channel_type="slack", enabled=False, config={"webhook_url": "https://hooks.example.com/b"},
    )),
    "save_approval": lambda values: storage.save_approval(ApprovalRequest(
        id=values["approval_id"], agent_id="error-budget-agent", action_id=str(uuid.uuid4()),
        action_type="enforce_deployment_freeze", description="B's freeze", reasoning="B's", status="approved",
    )),
    "save_alert_rule": lambda values: storage.save_alert_rule({
        "id": values["rule_id"], "service_name": "b-svc", "operation_name": "b-op", "metric_name": "error_rate",
        "threshold": 0.9, "enabled": False,
    }),
    "save_slo": lambda values: storage.save_slo(SloDefinition(
        id=values["slo_id"], name="B's SLO", service_name="b-svc", operation_name="b-op",
        slo_type=SloType.AVAILABILITY, target=0.5,
    )),
    "save_slo_budget": lambda values: storage.save_slo_budget(SloBudget(slo_id=values["slo_id"], budget_remaining=0.0, burn_rate=99.0)),
    "save_slo_proposal": lambda values: storage.save_slo_proposal(SloProposal(
        id=values["proposal_id"], agent_id="slo-agent", service_name="b-svc", operation_name="b-op",
        slo_type=SloType.LATENCY, proposed_target=1.0, reasoning="B's proposal", observed_baseline=1.0, headroom_pct=1.0,
    )),
    "save_incident": lambda values: storage.save_incident(Incident(
        id=values["incident_id"], title="B's outage", severity=Severity.LOW, service_name="b-svc",
    )),
}


async def _tenant_a_rows(values: Mapping[str, str]) -> dict[str, object]:
    """What tenant A holds of each row a save above names."""
    channel = await storage.get_channel(values["channel_id"])
    approval = await storage.get_approval(values["approval_id"])
    rule = await storage.get_alert_rule(values["rule_id"])
    slo = await storage.get_slo(values["slo_id"])
    budget = await storage.get_slo_budget(values["slo_id"])
    proposal = await storage.get_slo_proposal(values["proposal_id"])
    incident = await storage.get_incident(values["incident_id"])
    return {
        "save_channel": (channel.name, channel.channel_type, channel.enabled, channel.config),
        "save_approval": (approval.description, approval.status),
        "save_alert_rule": (rule["created_by"], rule["threshold"], rule["enabled"]),
        "save_slo": (slo.name, slo.target),
        "save_slo_budget": (budget.budget_remaining, budget.burn_rate),
        "save_slo_proposal": (proposal.reasoning, proposal.proposed_target),
        "save_incident": (incident.title, incident.severity),
    }


@pytest.mark.parametrize("method", sorted(_STORAGE_SAVES_BY_ID))
async def test_storage_saves_cant_reach_another_tenants_rows(isolated_test_tenant, method):
    from agenttel_server.platform.storage.tenant_rows import AnotherTenantsRowError

    tenant_a, mark = f"test_{uuid.uuid4().hex}", f"isomark{uuid.uuid4().hex}"
    values = await _seed_tenant_a(tenant_a, mark)
    before = await _tenant_a_rows(values)
    set_tenant_id(isolated_test_tenant)

    with pytest.raises(AnotherTenantsRowError):
        await _STORAGE_SAVES_BY_ID[method](values)

    set_tenant_id(tenant_a)
    assert (await _tenant_a_rows(values))[method] == before[method]
    set_tenant_id(isolated_test_tenant)


async def test_an_agents_log_lines_stay_with_their_tenant(client, isolated_test_tenant, all_agents):
    agent = agent_registry.get(next(iter(all_agents)))
    other, mine = f"test_{uuid.uuid4().hex[:8]}", isolated_test_tenant
    set_tenant_id(other)
    for i in range(agent._max_log_buffer + 1):
        agent._emit_log("info", f"theirs {i}")
    set_tenant_id(mine)
    agent._emit_log("info", "ours")

    data = (await client.get(f"/api/agents/{agent.id}/logs")).json()["data"]

    # Another tenant's busy cycles neither show here nor push this tenant's lines out.
    assert [entry["message"] for entry in data["entries"]] == ["ours"]
    assert data["total_buffered"] == 1
    set_tenant_id(other)
    assert agent.log_count() == agent._max_log_buffer
    set_tenant_id(mine)


async def test_store_reads_without_routes_stay_with_their_tenant(isolated_test_tenant):
    """Telemetry store reads that no route serves yet, so the sweep above can't reach them: tenant A's
    telemetry carries a marker, and tenant B's reads, unfiltered, never return it."""
    from pydantic_core import to_json

    from agenttel_server.models.telemetry_store import (
        K8sEvent,
        K8sEventQuery,
        K8sMetricPoint,
        K8sMetricQuery,
        K8sPodQuery,
        K8sSeriesQuery,
        K8sWorkloadEventQuery,
        OperationKey,
        ServiceClusterQuery,
        SpanRecord,
    )
    from agenttel_server.platform.telemetry_store import telemetry_store

    mine, other = isolated_test_tenant, f"test_{uuid.uuid4().hex[:8]}"
    mark, now = f"mark{uuid.uuid4().hex[:10]}", datetime.now(timezone.utc)
    await telemetry_store.write_k8s_metric_points(mine, [K8sMetricPoint(
        cluster=mark, namespace=mark, object_kind="pod", object_name=f"{mark}-pod", pod=f"{mark}-pod",
        metric_name="k8s.pod.phase", attributes={"note": mark}, resource_attributes={"k8s.namespace.name": mark},
        timestamp=now - timedelta(minutes=5), value=2.0, service_name=mark,
    )])
    await telemetry_store.write_k8s_events(mine, [K8sEvent(**{
        "uid": mark, "cluster": mark, "namespace": mark, "object_kind": "pod", "object_name": f"{mark}-pod",
        "reason": "BackOff", "type": "Warning", "seen_at": now - timedelta(minutes=5),
        "detail_codes": ["insufficient_cpu"],
    }), K8sEvent(
        uid=f"{mark}-scaled", cluster=mark, namespace=mark, object_kind="deployment", object_name=mark,
        reason="ScalingReplicaSet", type="Normal", seen_at=now - timedelta(minutes=5),
    )])
    when = now - timedelta(minutes=5)
    await telemetry_store.write_spans(mine, [SpanRecord(
        trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], service_name=mark, operation_name="op",
        start_time=when - timedelta(milliseconds=10), end_time=when, duration_ms=10.0,
        resource_attributes={"k8s.cluster.name": mark, "k8s.namespace.name": mark, "k8s.deployment.name": mark},
    ), SpanRecord(  # from a Collector that names no cluster
        trace_id=uuid.uuid4().hex, span_id=uuid.uuid4().hex[:16], service_name=mark, operation_name="op",
        start_time=when - timedelta(milliseconds=10), end_time=when, duration_ms=10.0,
        resource_attributes={"k8s.namespace.name": mark, "k8s.deployment.name": mark},
    )])
    reads = {
        "k8s_metric_values": lambda tenant: telemetry_store.k8s_metric_values(tenant, K8sMetricQuery(), now=now),
        "k8s_events": lambda tenant: telemetry_store.k8s_events(tenant, K8sEventQuery(), now=now),
        "service_workloads": lambda tenant: telemetry_store.service_workloads(tenant, now - timedelta(hours=1), now=now),
        "k8s_pod_workloads": lambda tenant: telemetry_store.k8s_pod_workloads(tenant, K8sPodQuery(), now=now),
        "k8s_workload_events": lambda tenant: telemetry_store.k8s_workload_events(tenant, K8sWorkloadEventQuery(
            cluster=mark, namespace=mark, workload_kind="deployment", workload_name=mark,
        ), now=now),
        "k8s_metric_series": lambda tenant: telemetry_store.k8s_metric_series(tenant, K8sSeriesQuery(), now=now),
        "service_clusters": lambda tenant: telemetry_store.service_clusters(
            tenant, ServiceClusterQuery(services=[mark]), now=now,
        ),
    }
    for name, read in reads.items():
        assert mark in to_json(await read(mine)).decode(), name
        assert mark not in to_json(await read(other)).decode(), name
    # The events' detail codes: the owner's two event reads give each event's as written, the other tenant's no event.
    written = {mark: ["insufficient_cpu"], f"{mark}-scaled": []}
    found = {e.uid: e.model_dump().get("detail_codes") for e in await reads["k8s_events"](mine)}
    assert found == written
    found = {e.uid: e.model_dump().get("detail_codes") for e in await reads["k8s_workload_events"](mine)}
    assert found and found == {uid: written[uid] for uid in found}
    for name in ("k8s_events", "k8s_workload_events"):
        assert await reads[name](other) == [], name
    # The service's own reads of its k8s point carry no marker text: checked directly.
    for tenant, found in ((mine, True), (other, False)):
        series = await telemetry_store.metric_series(
            tenant, mark, None, "k8s.pod.phase", now - timedelta(hours=1), now, timedelta(minutes=1), now=now,
        )
        assert [(b.count, b.sum) for b in series] == ([(1, 2.0)] if found else []), tenant
        latest = await telemetry_store.latest_metric_values(tenant, now - timedelta(hours=1))
        assert latest.get(OperationKey(mark, "")) == ({"k8s.pod.phase": 2.0} if found else None), tenant

