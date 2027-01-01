"""OTLP metric exports as the OpenTelemetry Collector's k8s_cluster and kubeletstats receivers send them: on a
resource that names a k8s object and has no ``service.name``.

    pod(...)               a pod's resource attributes: its cluster, namespace, name, uid and deployment
    k8s_sum_export(...)    one sum point of that resource: cumulative, delta or with no temporality
    k8s_gauge_export(...)  one gauge point of that resource

Times are ``tests.kit.otlp_metrics``' (``nanos``, ``every_minute``): an export is stamped with the time it was
taken, and a cumulative point with the start it has counted from.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime

from tests.kit.otlp_metrics import CUMULATIVE, DELTA, UNSPECIFIED, every_minute, nanos

__all__ = ["CUMULATIVE", "DELTA", "UNSPECIFIED", "every_minute", "k8s_gauge_export", "k8s_sum_export", "nanos", "pod"]


def pod(name: str = "checkout-1", uid: str = "uid-1") -> dict[str, str]:
    """A pod of the ``checkout`` deployment, as kubeletstats and the k8sattributes processor name it."""
    return {
        "k8s.cluster.name": "prod",
        "k8s.namespace.name": "shop",
        "k8s.pod.name": name,
        "k8s.pod.uid": uid,
        "k8s.deployment.name": "checkout",
    }


def _attributes(values: Mapping[str, str]) -> list[dict]:
    return [{"key": key, "value": {"stringValue": value}} for key, value in values.items()]


def _export(resource: Mapping[str, str], metric: dict) -> dict:
    return {
        "resourceMetrics": [{
            "resource": {"attributes": _attributes(resource)},
            "scopeMetrics": [{"scope": {"name": "kubeletstats"}, "metrics": [metric]}],
        }],
    }


def _point(value: float, start: datetime | None, at: datetime, attributes: Mapping[str, str] | None) -> dict:
    point = {"asDouble": float(value), "timeUnixNano": nanos(at), "attributes": _attributes(attributes or {})}
    if start is not None:
        point["startTimeUnixNano"] = nanos(start)
    return point


def k8s_sum_export(
    resource: Mapping[str, str], name: str, value: float, *, temporality: int, start: datetime | None, at: datetime,
    monotonic: bool = True, unit: str = "", attributes: Mapping[str, str] | None = None,
) -> dict:
    """One sum point: a counter's total since ``start`` (cumulative) or its increase over [start, at) (delta)."""
    return _export(resource, {
        "name": name, "unit": unit,
        "sum": {
            "dataPoints": [_point(value, start, at, attributes)],
            "aggregationTemporality": temporality, "isMonotonic": monotonic,
        },
    })


def k8s_gauge_export(
    resource: Mapping[str, str], name: str, value: float, *, at: datetime, unit: str = "",
    attributes: Mapping[str, str] | None = None,
) -> dict:
    """One gauge point, as the k8s_cluster receiver sends its metrics."""
    return _export(resource, {"name": name, "unit": unit, "gauge": {"dataPoints": [_point(value, None, at, attributes)]}})
