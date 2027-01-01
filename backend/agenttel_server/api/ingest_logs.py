"""OTLP logs ingestion endpoint.

Receives ``ExportLogsServiceRequest`` payloads, writes log records through
the telemetry store, and, once they're stored, routes AgentTel-specific
events to the agents. An AgentTel deploy log that
names a version the service hadn't run before is recorded as a deploy
(platform/deployments.py, source "log"). A log that carries a k8s Event
(telemetry_store/k8s.py) is also stored as one, after the logs. The Event's
message text is kept in neither: the log is stored without it (a k8sobjects
body without its message and note, the k8s_events receiver's body as ""), so
the marker and deploy checks, which read the body as stored, never see it.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone

from fastapi import APIRouter, Depends

from agenttel_server.api.otlp_codec import PROTOBUF_BODY_DOC, OtlpRoute
from agenttel_server.api.otlp_values import (
    any_value,
    body_value_text,
    flat_attributes,
    log_body_text,
    resource_as_text,
    scalar_attributes,
)
from agenttel_server.config import settings
from agenttel_server.middleware.ingest_auth import IngestionContext, verify_ingest_api_key
from agenttel_server.models.deployment import DeploymentSource
from agenttel_server.models.events import AgentEvent, EventType
from agenttel_server.models.otlp import ExportLogsServiceRequest, OtlpResource
from agenttel_server.models.service import capped_name
from agenttel_server.models.telemetry import old_attribute_used
from agenttel_server.models.telemetry_store import K8sEvent, LogRecord, kept_from
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.deployments import ENVIRONMENT_KEYS, deploy_tracker, environment_of
from agenttel_server.platform.ingest_stats import ingest_stats
from agenttel_server.platform.telemetry.ingest_events import ingest_events
from agenttel_server.platform.telemetry.span_records import FUTURE_TOLERANCE
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.k8s import event_log_body, k8s_event, k8s_event_source

logger = logging.getLogger(__name__)

# OtlpRoute lets the OTLP route below take protobuf and gzip bodies as well as JSON.
router = APIRouter(route_class=OtlpRoute)


def _extract_service_name(resource: OtlpResource) -> str:
    """Pull ``service.name`` from OTLP resource attributes, cut as span ingest cuts it (capped_name)."""
    for kv in resource.attributes:
        if kv.key == "service.name":
            v = kv.value
            return capped_name(v.string_value or str(v.int_value or ""))
    return ""


async def _route_agenttel_event(body_text: str, service_name: str, attrs: dict, recorded_at: str) -> None:
    """Route AgentTel-specific log events to the agents.

    Publishes typed AgentEvent objects so that agent subscribers receive
    properly structured events via their EventType subscriptions.
    """
    safe_attrs = {k: v for k, v in attrs.items() if isinstance(v, (str, int, float, bool))}

    if "agenttel.anomaly.detected" in body_text:
        await ingest_events.publish(AgentEvent(
            event_type=EventType.ANOMALY_DETECTED,
            source_agent="ingestion-pipeline",
            data={"service": service_name, "body": body_text, **safe_attrs},
        ))
    elif "agenttel.slo.budget_alert" in body_text:
        await ingest_events.publish(AgentEvent(
            event_type=EventType.BUDGET_ZONE_CHANGED,
            source_agent="ingestion-pipeline",
            data={"service": service_name, "body": body_text},
        ))
    elif "agenttel.dependency.state_change" in body_text:
        await ingest_events.publish(AgentEvent(
            event_type=EventType.ALERT_FIRED,
            source_agent="ingestion-pipeline",
            data={"service": service_name, "body": body_text, "type": "dependency_change"},
        ))


# Where a deploy log names its version and environment: the registry's and OTel's
# names first, then the old agenttel.deploy.* ones (accepted for one release),
# then plain ones. The resource's service.version is the fallback.
_DEPLOY_VERSION_KEYS = ("agenttel.deployment.version", "agenttel.deploy.version", "deploy.version", "version")
_DEPLOY_ENVIRONMENT_KEYS = (*ENVIRONMENT_KEYS, "agenttel.deploy.environment", "deploy.environment", "environment")
_OLD_DEPLOY_KEYS = {
    "agenttel.deploy.version": "agenttel.deployment.version",
    "agenttel.deploy.environment": "deployment.environment",
}
# What a sender writes when it doesn't know its version: no version.
_NO_VERSION = ("", "unknown")


def _named(value: object) -> bool:
    """A value that can name a version or an environment: not missing, empty, a list or a map.

    Attributes and the resource reach the deploy check through ``scalar_attributes``, so an
    array, kvlist or bytes value never gets here; a JSON body can still hold lists and maps.
    """
    return value not in (None, "") and not isinstance(value, (list, dict))


def _first(fields: dict, keys: tuple[str, ...]) -> str | None:
    for key in keys:
        value = fields.get(key)
        if _named(value):
            if key in _OLD_DEPLOY_KEYS:
                old_attribute_used(key, _OLD_DEPLOY_KEYS[key])
            return str(value)
    return None


def _version(fields: dict, resource: Mapping[str, object]) -> str | None:
    """The version a deploy log names, else its resource's service.version."""
    named = {**fields, "service.version": resource.get("service.version")}
    for key in (*_DEPLOY_VERSION_KEYS, "service.version"):
        value = named.get(key)
        if _named(value) and str(value).strip().lower() not in _NO_VERSION:
            if key in _OLD_DEPLOY_KEYS:
                old_attribute_used(key, _OLD_DEPLOY_KEYS[key])
            return str(value)
    return None


def _deploy_log(
    body_text: str, attrs: dict, resource: Mapping[str, object], *, text_body: bool,
) -> tuple[str, str | None] | None:
    """(version, environment) when the record is an AgentTel deploy log that names a version.

    The SDK's ``agenttel.deployment.info`` event names itself in the ``event.name``
    attribute and carries a JSON body (``{"version": "2.3.1", ...}``); other senders
    put ``agenttel.deploy`` in a string body and the version in attributes. A log
    that merely mentions a deploy is not one, nor is a structured body (``text_body``
    False) whose JSON text happens to hold the marker.
    """
    marked = str(attrs.get("event.name") or "").startswith("agenttel.deploy")
    if not (marked or (text_body and "agenttel.deploy" in body_text)):
        return None
    fields = attrs
    try:
        body = json.loads(body_text)
    except (ValueError, RecursionError):
        body = None
    if isinstance(body, dict):
        fields = {**body, **attrs}
    version = _version(fields, resource)
    if version is None:
        return None
    return version, _first(fields, _DEPLOY_ENVIRONMENT_KEYS) or environment_of(resource)


# OTel severity numbers for logs that send only the text.
_SEVERITY_NUMBERS = {"TRACE": 1, "DEBUG": 5, "INFO": 9, "WARN": 13, "WARNING": 13, "ERROR": 17, "FATAL": 21}


def _dedup_token(tenant_id: str, records: Sequence[LogRecord]) -> str:
    """The same for a batch resent as is (logs carry no ids of their own)."""
    digest = hashlib.sha256(tenant_id.encode())
    for record in records:
        digest.update(b"\0" + record.model_dump_json().encode())
    return digest.hexdigest()


@router.post("/v1/logs", tags=["otlp"], openapi_extra=PROTOBUF_BODY_DOC)
async def otlp_logs(
    request: ExportLogsServiceRequest,
    _key: IngestionContext = Depends(verify_ingest_api_key),
) -> dict:
    """OTLP HTTP logs receiver -- stores log records and routes events.

    One ``write_logs`` call per request; if the store can't take it, the
    request fails with 503 and the exporter retries. Log bodies containing
    AgentTel event markers (e.g. ``agenttel.anomaly.detected``) are routed
    to the agents only after the write succeeds. Records older than the log
    retention are reported as OTLP partial success.
    """
    now = datetime.now(timezone.utc)
    oldest = kept_from(settings.retention_event_days, now)  # None: kept forever
    records: list[LogRecord] = []
    events: list[tuple[str, str, dict, str]] = []
    deploys: list[tuple[str, str, str | None, datetime]] = []
    k8s_events: list[K8sEvent] = []
    rejected = 0

    for rl in request.resource_logs:
        service_name = _extract_service_name(rl.resource)
        resource = resource_as_text(rl.resource.attributes)
        deploy_resource = scalar_attributes(rl.resource.attributes)
        for sl in rl.scope_logs:
            for log_record in sl.log_records:
                body = any_value(log_record.body) if log_record.body is not None else None
                attrs = flat_attributes(log_record.attributes)
                # A k8s Event's text can hold anything a probe or a controller prints: stored nowhere.
                source = k8s_event_source(body, attrs, resource)
                body_text = (
                    body_value_text(event_log_body(body, source)) if source else log_body_text(log_record.body)
                )
                # Markers are matched in a string body only, never in a map or list's JSON text.
                text_body = log_record.body is not None and log_record.body.string_value is not None
                severity = log_record.severity_text or "INFO"
                # The record's time, else when the collector observed it (OTel's log data model), else now.
                # Only a record with neither gets a new time, and so a new dedup token, when it is resent.
                nanos = log_record.time_unix_nano or log_record.observed_time_unix_nano
                when = datetime.fromtimestamp(nanos / 1e9, tz=timezone.utc) if nanos else now
                if when > now + FUTURE_TOLERANCE:
                    when = now
                if oldest is not None and when < oldest:
                    rejected += 1
                    continue
                records.append(LogRecord(
                    timestamp=when,
                    service_name=service_name,
                    severity_text=severity,
                    severity_number=log_record.severity_number or _SEVERITY_NUMBERS.get(severity.upper(), 9),
                    body=body_text,
                    trace_id=log_record.trace_id or "",
                    span_id=log_record.span_id or "",
                    attributes={k: v for k, v in attrs.items() if v is not None},
                    resource_attributes=resource,
                ))
                k8s = k8s_event(
                    body, attrs, resource, log_record.severity_text or "", log_record.severity_number or 0, when,
                )
                if k8s is not None:
                    k8s_events.append(k8s)
                # AgentTel-specific events and deploys, routed once stored
                if text_body and "agenttel." in body_text:
                    events.append((body_text, service_name, attrs, when.isoformat()))
                deploy = (
                    _deploy_log(
                        body_text, scalar_attributes(log_record.attributes), deploy_resource, text_body=text_body,
                    )
                    if service_name else None
                )
                if deploy is not None:
                    deploys.append((service_name, *deploy, when))

    if records:
        tenant_id = get_tenant_id()
        token = _dedup_token(tenant_id, records)
        await telemetry_store.write_logs(tenant_id, records, dedup_token=token)
        # After the logs, under their token: if this fails the exporter resends, and the events are stored then.
        # The logs are stored once if each record carries a time or an observed time, as the k8s receivers'
        # records do; a record with neither is stored again.
        if k8s_events:
            await telemetry_store.write_k8s_events(tenant_id, k8s_events, dedup_token=token)
    for event in events:
        await _route_agenttel_event(*event)
    for service, version, environment, when in deploys:
        try:
            await deploy_tracker.observe(
                service, version, at=when, environment=environment, source=DeploymentSource.LOG,
            )
        except Exception:
            logger.warning("deploy log of %s %s not checked", service, version, exc_info=True)

    processed = len(records)
    await ingest_stats.record_logs(count=processed, tenant_id=_key.tenant_id)
    logger.info("OTLP /v1/logs: processed %d log records", processed)
    body: dict = {"data": {"processed": processed, "rejected": rejected}, "error": None}
    if rejected:
        body["partialSuccess"] = {
            "rejectedLogRecords": rejected,
            "errorMessage": "log records older than the log retention were dropped",
        }
    return body
