"""OTLP as the OpenTelemetry Collector sends Kubernetes data with the Helm chart's presets: its k8s_cluster and
kubeletstats receivers' metrics after the k8sattributes processor, and Events from its k8sobjects and k8s_events
receivers.

    container_resource(...)  a pod's container as the k8s_cluster receiver names it after the k8sattributes
                             processor: every k8s.* and container.* attribute, and service.name (the deployment),
                             service.version (the image tag), service.namespace and service.instance.id
    pod_resource(...)        a pod as kubeletstats names it, with the same service.* attributes
    export(...)              one resource's metrics as OTLP JSON for ``/v1/metrics``
    gauge(...), counter(...) one metric with one point: a gauge, or a monotonic cumulative sum
    core_event(...)          a core/v1 Event;  events_v1(...) an events.k8s.io/v1 Event
    watched(...), pulled(...) a k8sobjects receiver's body in watch mode, or in pull mode; body_record(...) its record
    k8s_events_record(...)   the k8s_events receiver's record: the message as the body
    logs(...)                log records under their resources as OTLP JSON for ``/v1/logs``
    go_time(...)             a time as Go's ``time.String()`` writes it, as the k8s_events receiver sends
                             ``k8s.event.start_time``

The k8sattributes processor gives a pod's metrics a ``service.name`` and puts a pod's own metrics (its phase,
its status reason) on the resource of its container. Times are ``tests.kit.otlp_metrics``' (``nanos``).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import datetime, timezone

from tests.kit.otlp_k8s import CUMULATIVE, every_minute
from tests.kit.otlp_metrics import nanos

__all__ = [
    "CLUSTER", "CLUSTER_SCOPE", "CUMULATIVE", "KUBELET_SCOPE", "POD_NAME", "body_record", "container_resource",
    "core_event", "counter", "events_v1", "every_minute", "export", "gauge", "go_time", "k8s_events_record", "logs",
    "nanos", "pod_resource", "pulled", "rfc3339", "watched",
]

CLUSTER_SCOPE = {
    "name": "github.com/open-telemetry/opentelemetry-collector-contrib/receiver/k8sclusterreceiver",
    "version": "0.167.0",
}
KUBELET_SCOPE = {
    "name": "github.com/open-telemetry/opentelemetry-collector-contrib/receiver/kubeletstatsreceiver",
    "version": "0.167.0",
}
POD_NAME = "checkout-7d9f-abcde"
CLUSTER = {"k8s.cluster.name": "prod"}  # an Event's resource from the k8sobjects receiver


def pod_resource(*, service: bool = True, pod: str = POD_NAME) -> dict[str, object]:
    """A pod of the ``checkout`` deployment in ``shop``, after the k8sattributes processor."""
    resource: dict[str, object] = {
        "k8s.cluster.name": "prod",
        "k8s.cluster.uid": "cluster-uid-1",
        "k8s.namespace.name": "shop",
        "k8s.node.name": "node-1",
        "k8s.pod.name": pod,
        "k8s.pod.uid": f"uid-{pod}",
        "k8s.pod.start_time": "2026-12-20T15:00:00Z",
        "k8s.replicaset.name": "checkout-7d9f",
        "k8s.replicaset.uid": "rs-uid-1",
        "k8s.deployment.name": "checkout",
    }
    if service:
        resource |= {
            "service.name": "checkout",
            "service.version": "1.4.2",
            "service.namespace": "shop",
            "service.instance.id": f"shop.{pod}",
        }
    return resource


def container_resource(*, service: bool = True, pod: str = POD_NAME, container: str = "app") -> dict[str, object]:
    """The resource the k8s_cluster receiver sends a container's metrics on, and its pod's phase and status
    reason, after the k8sattributes processor."""
    resource = pod_resource(service=service, pod=pod) | {
        "k8s.container.name": container,
        "container.id": "containerd-0123abcd",
        "container.image.name": "registry.example/shop/checkout",
        "container.image.tag": "1.4.2",
        "container.image.tags": ["1.4.2"],
        "k8s.container.status.last_terminated_reason": "OOMKilled",
    }
    if service:
        resource["service.instance.id"] = f"shop.{pod}.{container}"
    return resource


def _any(value: object) -> dict:
    """A value as OTLP JSON's AnyValue."""
    if isinstance(value, Mapping):
        return {"kvlistValue": {"values": [{"key": str(k), "value": _any(v)} for k, v in value.items()]}}
    if isinstance(value, (list, tuple)):
        return {"arrayValue": {"values": [_any(v) for v in value]}}
    if isinstance(value, bool):
        return {"boolValue": value}
    if isinstance(value, int):
        return {"intValue": str(value)}
    if isinstance(value, float):
        return {"doubleValue": value}
    return {"stringValue": str(value)}


def _attributes(values: Mapping[str, object]) -> list[dict]:
    return [{"key": key, "value": _any(value)} for key, value in values.items()]


def export(resource: Mapping[str, object], *metrics: dict, scope: Mapping[str, str] = CLUSTER_SCOPE) -> dict:
    """One resource's metrics, in one scope."""
    return {
        "resourceMetrics": [{
            "resource": {"attributes": _attributes(resource)},
            "scopeMetrics": [{"scope": dict(scope), "metrics": list(metrics)}],
        }],
    }


def _point(value: float, at: datetime, start: datetime | None, attributes: Mapping[str, object] | None) -> dict:
    point: dict = {"timeUnixNano": nanos(at), "attributes": _attributes(attributes or {})}
    point |= {"asInt": str(int(value))} if float(value).is_integer() else {"asDouble": float(value)}
    if start is not None:
        point["startTimeUnixNano"] = nanos(start)
    return point


def gauge(name: str, value: float, *, at: datetime, unit: str = "", attributes: Mapping[str, object] | None = None) -> dict:
    return {"name": name, "unit": unit, "gauge": {"dataPoints": [_point(value, at, None, attributes)]}}


def counter(name: str, value: float, *, start: datetime, at: datetime, unit: str = "") -> dict:
    """A monotonic cumulative sum's point: its total since ``start``."""
    return {
        "name": name, "unit": unit,
        "sum": {
            "dataPoints": [_point(value, at, start, None)], "aggregationTemporality": CUMULATIVE, "isMonotonic": True,
        },
    }


# --- Events ----------------------------------------------------------------------------------------------------


def rfc3339(when: datetime, *, fraction: bool = False) -> str:
    """A time as the Kubernetes API writes it: whole seconds (``firstTimestamp``), or with microseconds
    (``eventTime``)."""
    when = when.astimezone(timezone.utc)
    return when.strftime("%Y-%m-%dT%H:%M:%S.%fZ" if fraction else "%Y-%m-%dT%H:%M:%SZ")


def go_time(when: datetime) -> str:
    """A time as Go's ``time.String()`` writes a UTC one, whole seconds: ``2026-12-20 15:48:51 +0000 UTC``."""
    return when.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S +0000 UTC")


def core_event(
    uid: str | None, *, message: str = "Back-off restarting failed container", count: int = 1,
    reason: str = "BackOff", type_: str = "Warning", pod: str = "checkout-1", **fields: object,
) -> dict:
    """A core/v1 Event about a pod of ``shop``, with ``fields`` added (firstTimestamp, eventTime, ...)."""
    metadata: dict[str, object] = {"name": f"{pod}.17a2", "namespace": "shop"}
    if uid is not None:
        metadata["uid"] = uid
    return {
        "kind": "Event", "apiVersion": "v1", "metadata": metadata,
        "involvedObject": {"kind": "Pod", "name": pod, "namespace": "shop"},
        "reason": reason, "message": message, "type": type_, "count": count,
        "source": {"component": "kubelet", "host": "node-1"}, **fields,
    }


def events_v1(
    uid: str, *, note: str = "Scaled up replica set checkout-7d9f to 3", count: int | None = None,
    reason: str = "ScalingReplicaSet", type_: str = "Normal", **fields: object,
) -> dict:
    """An events.k8s.io/v1 Event about the ``checkout`` deployment, with ``fields`` added (eventTime, ...)."""
    event: dict[str, object] = {
        "kind": "Event", "apiVersion": "events.k8s.io/v1",
        "metadata": {"name": "checkout.17a3", "namespace": "shop", "uid": uid},
        "regarding": {"kind": "Deployment", "name": "checkout", "namespace": "shop"},
        "reason": reason, "note": note, "type": type_, "reportingController": "deployment-controller",
        **fields,
    }
    if count is not None:
        event["series"] = {"count": count, "lastObservedTime": "2026-12-20T15:49:00.000000Z"}
    return event


def watched(event: Mapping[str, object], watch_type: str = "MODIFIED") -> dict:
    """The k8sobjects receiver's body in watch mode."""
    return {"type": watch_type, "object": dict(event)}


def pulled(event: Mapping[str, object]) -> dict:
    """The k8sobjects receiver's body in pull mode: the Event itself."""
    return dict(event)


def k8s_events_record(
    uid: str, *, message: str = "Scaled up replica set checkout-7d9f to 3", count: int = 1,
    start_time: str | None = None, at: datetime, severity: tuple[str, int] = ("Normal", 9),
) -> tuple[dict[str, object], dict]:
    """(resource, record) as the k8s_events receiver sends an Event about the ``checkout`` deployment: the
    message as the body, the record's time the event's own, ``k8s.event.start_time`` in Go's form."""
    resource: dict[str, object] = {
        "k8s.cluster.name": "prod", "k8s.node.name": "",
        "k8s.object.kind": "Deployment", "k8s.object.name": "checkout", "k8s.object.uid": "deploy-uid-1",
        "k8s.object.api_version": "apps/v1", "k8s.object.resource_version": "4711", "k8s.object.fieldpath": "",
    }
    attributes: dict[str, object] = {
        "k8s.event.reason": "ScalingReplicaSet", "k8s.event.action": "", "k8s.event.name": "checkout.17a3",
        "k8s.event.uid": uid, "k8s.namespace.name": "shop", "k8s.event.count": count,
        "k8s.event.reporting_controller": "deployment-controller", "k8s.event.reporting_instance": "",
    }
    if start_time is not None:
        attributes["k8s.event.start_time"] = start_time
    record = {
        "timeUnixNano": nanos(at), "severityText": severity[0], "severityNumber": severity[1],
        "body": _any(message), "attributes": _attributes(attributes),
    }
    return resource, record


def body_record(body: object, *, at: datetime) -> dict:
    """A k8sobjects receiver's record: ``body`` (a map, or any value), stamped ``at``."""
    return {"timeUnixNano": nanos(at), "body": _any(body)}


def logs(*resource_records: tuple[Mapping[str, object], Sequence[dict]]) -> dict:
    """Log records under their resources, as OTLP JSON for ``/v1/logs``."""
    return {"resourceLogs": [
        {"resource": {"attributes": _attributes(resource)}, "scopeLogs": [{"logRecords": list(records)}]}
        for resource, records in resource_records
    ]}
