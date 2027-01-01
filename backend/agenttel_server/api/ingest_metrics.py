"""OTLP metrics ingestion endpoint.

Receives ``ExportMetricsServiceRequest`` payloads, extracts numeric data
points from gauge, sum, and histogram metrics, and writes them through the
telemetry store. The worker's derive pass puts each metric's latest value in
the ``metrics`` snapshot; ingest writes no control-plane state.

Every sum and histogram point stored says what happened in its own interval, whatever
temporality the app sent. A DELTA point already does. A CUMULATIVE one (the OpenTelemetry
SDKs' default) holds everything since its stream's start, so a monotonic sum or a histogram
sent so is turned into the difference from the stream's previous point
(``platform/telemetry/cumulative.py``): a counter is stored as its increase, and a histogram
goes through the DELTA path as a point of that interval, so it gives the interval's requests
a minute, p50, p99, mean and error rate. A cumulative point gives its interval's figures once
its stream has a previous point; the first is only the reference. A restart starts a new
count. Gauges and non-monotonic sums are stored as they come. A monotonic sum or a histogram
with no aggregation temporality is refused, reported as OTLP partial success.

A metric on a resource that names a k8s object (as the OTel Collector's k8s_cluster and
kubeletstats receivers send them) is a k8s metric when the resource has no ``service.name``,
or when its name starts with ``k8s.`` or ``container.`` (the semantic conventions' Kubernetes
and container names) and is a gauge or a sum: the Collector's k8sattributes processor gives a
pod's and a container's metrics a ``service.name``, so the resource alone doesn't say. The test is per metric: the
resource's other metrics are its service's. A k8s metric's gauge and sum points are kept as
k8s metric points (``platform/telemetry_store/k8s.py``), the ``service.*`` attributes among
the resource's, a cumulative monotonic sum as its increase since the stream's previous point,
as above. A histogram is a k8s metric only on a resource with no ``service.name``, where it
is dropped, as is every point of a resource with no ``service.name`` that names no k8s object;
a ``k8s.*`` or ``container.*`` histogram on a resource with one is the service's, read as any. A k8s point keeps its resource's ``service.name`` (cut as the
service's own points are), and that service's metric series and latest values read it among its own
points, under operation ``""``, as they read it before it was a k8s point.
"""

from __future__ import annotations

import hashlib
import logging
import math
from collections.abc import Sequence
from datetime import datetime, timezone

from fastapi import APIRouter, Depends

from agenttel_server.api.otlp_codec import PROTOBUF_BODY_DOC, OtlpRoute
from agenttel_server.api.otlp_values import flat_attributes, resource_as_text
from agenttel_server.config import settings
from agenttel_server.middleware.ingest_auth import IngestionContext, verify_ingest_api_key
from agenttel_server.models.otlp import (
    ExportMetricsServiceRequest,
    OtlpHistogramDataPoint,
    OtlpKeyValue,
    OtlpMetric,
    OtlpResource,
    OtlpResourceMetrics,
)
from agenttel_server.models.service import capped_name
from agenttel_server.models.telemetry_store import K8sMetricPoint, MetricPoint, kept_from
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.ingest_stats import ingest_stats
from agenttel_server.platform.metrics import STANDARD_METRICS, normalize_metric_name
from agenttel_server.platform.telemetry.cumulative import (
    Delta,
    StreamPoint,
    cumulative_streams,
    stream_id,
)
from agenttel_server.platform.telemetry.span_records import FUTURE_TOLERANCE
from agenttel_server.platform.telemetry_store import telemetry_store
from agenttel_server.platform.telemetry_store.attributes import read_back_all
from agenttel_server.platform.telemetry_store.k8s import K8sObject, k8s_metric_object, k8s_object

logger = logging.getLogger(__name__)

# OtlpRoute lets the OTLP route below take protobuf and gzip bodies as well as JSON.
router = APIRouter(route_class=OtlpRoute)

# Attribute keys we extract from data points to derive operation/status grouping
_ROUTE_KEYS = ("http.route", "url.path", "http.target")
_STATUS_KEY = "http.response.status_code"
_METHOD_KEY = "http.request.method"

# OTLP AggregationTemporality (opentelemetry/proto/metrics/v1/metrics.proto). UNSPECIFIED "MUST not be used".
AGGREGATION_TEMPORALITY_UNSPECIFIED = 0
AGGREGATION_TEMPORALITY_DELTA = 1
AGGREGATION_TEMPORALITY_CUMULATIVE = 2
# The standard name a request duration histogram's count is stored under: requests a minute.
RATE_METRIC = "throughput_rpm"
# The semantic conventions' Kubernetes and container metric names: on a resource that names a k8s object, a
# gauge or sum named so is a k8s metric even when the resource has a service.name (_on_k8s_path).
K8S_METRIC_PREFIXES = ("k8s.", "container.")


def _count_data_points(rm: OtlpResourceMetrics) -> int:
    """Count gauge/sum/histogram data points across a ResourceMetrics block."""
    total = 0
    for sm in rm.scope_metrics:
        for metric in sm.metrics:
            if metric.gauge:
                total += len(metric.gauge.data_points)
            if metric.sum:
                total += len(metric.sum.data_points)
            if metric.histogram:
                total += len(metric.histogram.data_points)
    return total


def _extract_service_name(resource: OtlpResource) -> str:
    """Pull ``service.name`` from OTLP resource attributes."""
    for kv in resource.attributes:
        if kv.key == "service.name":
            v = kv.value
            return v.string_value or str(v.int_value or "")
    return ""


def _on_k8s_path(metric: OtlpMetric, service_name: str) -> bool:
    """Whether a metric of a resource that names a k8s object is a k8s metric: every metric of one with no
    ``service.name`` (its histograms are dropped and counted there), and a gauge or sum named ``k8s.*`` or
    ``container.*`` of one with a ``service.name``. A histogram of a resource with a ``service.name`` is the
    service's, whatever its name: k8s metric points keep no histograms, and the k8s receivers send none."""
    if not service_name:
        return True
    return metric.histogram is None and metric.name.startswith(K8S_METRIC_PREFIXES)


def _k8s_target(rm: OtlpResourceMetrics, service_name: str) -> tuple[K8sObject | None, dict[str, str]]:
    """The k8s object a resource names and its attributes as text, ``service.name`` among them (a k8s point
    keeps the whole resource), or (None, {}) when it names none, or when it has a ``service.name`` and none of
    its metrics could be a k8s metric (nothing to look up)."""
    if service_name and not any(
        _on_k8s_path(metric, service_name) for sm in rm.scope_metrics for metric in sm.metrics
    ):
        return None, {}
    resource = resource_as_text(rm.resource.attributes)
    if service_name:
        resource["service.name"] = service_name
    target = k8s_object(resource)
    return (target, resource) if target is not None else (None, {})


def _extract_dp_attributes(attrs: list[OtlpKeyValue]) -> dict[str, str]:
    """Extract key attributes from OTLP data point for operation/status grouping."""
    result: dict[str, str] = {}
    for kv in attrs:
        if kv.key in _ROUTE_KEYS or kv.key in (_STATUS_KEY, _METHOD_KEY):
            v = kv.value
            result[kv.key] = v.string_value or str(v.int_value or v.double_value or "")
    return result


def _operation_from_attrs(attrs: dict[str, str]) -> str:
    """Derive operation_name from extracted attributes.

    Prefers ``http.route``, falls back to ``url.path`` / ``http.target``.
    Prepends HTTP method when available (e.g. ``GET /api/orders``).
    """
    route = ""
    for key in _ROUTE_KEYS:
        if key in attrs:
            route = attrs[key]
            break
    if not route:
        return ""
    method = attrs.get(_METHOD_KEY, "")
    return f"{method} {route}".strip()


def holds_own_interval(temporality: int, start_unix_nano: int, time_unix_nano: int) -> bool:
    """Whether a histogram point describes its own interval, [start, time), and only that.

    A DELTA point does: its count, buckets and sum are those of its interval's requests. A CUMULATIVE
    point (the OpenTelemetry SDKs' default) holds everything since its start, so it reaches here only
    as the DELTA point of the interval since its stream's previous point (``_observe_cumulative``):
    the OpenTelemetry data model's difference between two points of one stream. A point with no
    interval has none. Where spans come too, the operation's figures shown are the spans' own
    (server_values: the ``computed_*`` values first)."""
    return temporality == AGGREGATION_TEMPORALITY_DELTA and bool(start_unix_nano) and time_unix_nano > start_unix_nano


def _kept(name: str, own_interval: bool) -> bool:
    """An operation's figure (a standard name) comes only from a point of its own interval; a
    histogram AgentTel doesn't read as one is the app's own metric, kept as it comes."""
    return own_interval or name not in STANDARD_METRICS


def request_rate(temporality: int, count: int, start_unix_nano: int, time_unix_nano: int) -> float | None:
    """A histogram point's requests a minute: its count over its interval's minutes, or None when
    the point doesn't hold its own interval (``holds_own_interval``)."""
    if not holds_own_interval(temporality, start_unix_nano, time_unix_nano):
        return None
    return count / ((time_unix_nano - start_unix_nano) / 60e9)


def _estimate_percentiles(
    bucket_counts: list[int],
    explicit_bounds: list[float],
    total_count: int,
) -> tuple[float | None, float | None]:
    """Estimate p50 and p99 from histogram bucket counts via linear interpolation."""
    if total_count == 0 or not bucket_counts:
        return None, None

    # Build bounds: [-inf, b0, b1, ..., bn, +inf]
    # bucket_counts has len(explicit_bounds) + 1 entries
    bounds = list(explicit_bounds)

    p50: float | None = None
    p99: float | None = None
    cumulative = 0

    for i, count in enumerate(bucket_counts):
        prev_cum = cumulative
        cumulative += count

        for target_pct, label in [(0.50, "p50"), (0.99, "p99")]:
            target = total_count * target_pct
            if prev_cum < target <= cumulative and count > 0:
                # Determine bucket boundaries
                lower = bounds[i - 1] if i > 0 else 0.0
                upper = bounds[i] if i < len(bounds) else (lower * 2 if lower > 0 else 100.0)
                # Linear interpolation within bucket
                fraction = (target - prev_cum) / count
                value = lower + fraction * (upper - lower)
                if label == "p50":
                    p50 = value
                else:
                    p99 = value

    return p50, p99


@router.post("/v1/metrics", tags=["otlp"], openapi_extra=PROTOBUF_BODY_DOC)
async def otlp_metrics(
    request: ExportMetricsServiceRequest,
    _key: IngestionContext = Depends(verify_ingest_api_key),
) -> dict:
    """OTLP HTTP metrics receiver.

    Accepts typed ``ExportMetricsServiceRequest`` JSON, extracts gauge, sum,
    and histogram data points, and writes them through the telemetry store.
    Points older than the raw retention are reported as OTLP partial success.
    """
    dropped = 0
    refused = 0  # monotonic sum and histogram points with no aggregation temporality
    rows: list[tuple[str, str, str, float, str]] = []
    tenant_id = get_tenant_id()
    deltas = await _observe_cumulative(tenant_id, request)
    k8s_rows: list[_K8sRow] = []

    for rm in request.resource_metrics:
        service_name = _extract_service_name(rm.resource)
        target, resource = _k8s_target(rm, service_name)
        if not service_name and target is None:
            dropped += _count_data_points(rm)
            continue
        if target is not None:
            not_kept, no_temporality = _k8s_rows(rm, service_name, resource, deltas, k8s_rows)
            dropped += not_kept
            refused += no_temporality
            if not service_name:
                continue
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                if target is not None and _on_k8s_path(metric, service_name):
                    continue  # a k8s metric, taken above
                data_points = []
                cumulative = False
                if metric.gauge:
                    data_points = metric.gauge.data_points
                elif metric.sum:
                    data_points = metric.sum.data_points
                    if metric.sum.is_monotonic:
                        temporality = metric.sum.aggregation_temporality
                        if temporality == AGGREGATION_TEMPORALITY_UNSPECIFIED:
                            refused += len(data_points)
                            data_points = []
                        cumulative = temporality == AGGREGATION_TEMPORALITY_CUMULATIVE

                # Check if unit is seconds and target metric normalizes to _ms
                is_seconds = metric.unit == "s"

                for dp in data_points:
                    value = dp.as_double if dp.as_double is not None else float(dp.as_int or 0)
                    if cumulative:  # its increase over the interval since the stream's previous point
                        interval = deltas[id(dp)].interval
                        if interval is None or interval.value is None:
                            continue
                        value = interval.value
                    ts = (
                        datetime.fromtimestamp(
                            dp.time_unix_nano / 1e9, tz=timezone.utc,
                        ).isoformat()
                        if dp.time_unix_nano
                        else datetime.now(timezone.utc).isoformat()
                    )
                    dp_attrs = _extract_dp_attributes(dp.attributes)
                    op_name = _operation_from_attrs(dp_attrs)
                    normalized_name = normalize_metric_name(metric.name)
                    if is_seconds and normalized_name.endswith("_ms"):
                        value *= 1000.0
                    rows.append((service_name, op_name, normalized_name, value, ts))

                # Histogram support
                if metric.histogram:
                    is_seconds = metric.unit == "s"
                    temporality = metric.histogram.aggregation_temporality
                    histogram_points = metric.histogram.data_points
                    if temporality == AGGREGATION_TEMPORALITY_UNSPECIFIED:
                        refused += len(histogram_points)
                        histogram_points = []
                    elif temporality == AGGREGATION_TEMPORALITY_CUMULATIVE:
                        # Each as the DELTA point of its interval: the same path, so the interval's figures
                        histogram_points = [
                            _delta_point(hp, interval) for hp in histogram_points
                            if (interval := deltas[id(hp)].interval) is not None
                        ]
                        temporality = AGGREGATION_TEMPORALITY_DELTA
                    # Accumulate per-route counts for error_rate derivation
                    # key: (op_name, ts) → {total: int, errors: int}
                    route_counts: dict[tuple[str, str], dict[str, int]] = {}
                    # Requests a minute per route, from every status code's point (request_rate)
                    route_rates: dict[tuple[str, str], float] = {}

                    for hp in histogram_points:
                        ts = (
                            datetime.fromtimestamp(
                                hp.time_unix_nano / 1e9, tz=timezone.utc,
                            ).isoformat()
                            if hp.time_unix_nano
                            else datetime.now(timezone.utc).isoformat()
                        )
                        hp_attrs = _extract_dp_attributes(hp.attributes)
                        op_name = _operation_from_attrs(hp_attrs)
                        own_interval = holds_own_interval(temporality, hp.start_time_unix_nano, hp.time_unix_nano)

                        # Store count and mean
                        if hp.count and hp.count > 0:
                            count_name = normalize_metric_name(f"{metric.name}.count")
                            if count_name == RATE_METRIC:
                                rate = request_rate(temporality, hp.count, hp.start_time_unix_nano, hp.time_unix_nano)
                                if rate is not None:
                                    route_rates[(op_name, ts)] = route_rates.get((op_name, ts), 0.0) + rate
                            else:
                                rows.append((service_name, op_name, count_name, float(hp.count), ts))
                            if hp.sum is not None:
                                mean = hp.sum / hp.count
                                mean_name = normalize_metric_name(f"{metric.name}.mean")
                                if is_seconds and mean_name.endswith("_ms"):
                                    mean *= 1000.0
                                if _kept(mean_name, own_interval):
                                    rows.append((service_name, op_name, mean_name, mean, ts))

                        # Estimate percentiles from bucket distribution
                        p50, p99 = _estimate_percentiles(
                            hp.bucket_counts, hp.explicit_bounds, hp.count,
                        )
                        if p50 is not None:
                            p50_val = p50 * 1000.0 if is_seconds else p50
                            p50_name = normalize_metric_name(f"{metric.name}.p50")
                            if _kept(p50_name, own_interval):
                                rows.append((service_name, op_name, p50_name, p50_val, ts))
                        if p99 is not None:
                            p99_val = p99 * 1000.0 if is_seconds else p99
                            p99_name = normalize_metric_name(f"{metric.name}.p99")
                            if _kept(p99_name, own_interval):
                                rows.append((service_name, op_name, p99_name, p99_val, ts))

                        # Accumulate counts for error_rate derivation: an operation's figure, so only
                        # from a point of its own interval
                        if not own_interval:
                            continue
                        status_code = hp_attrs.get(_STATUS_KEY, "")
                        rk = (op_name, ts)
                        if rk not in route_counts:
                            route_counts[rk] = {"total": 0, "errors": 0}
                        route_counts[rk]["total"] += hp.count
                        if status_code:
                            try:
                                if int(status_code) >= 400:
                                    route_counts[rk]["errors"] += hp.count
                            except (ValueError, TypeError):
                                pass

                    # Emit error_rate metric per route
                    for (op, ts_val), counts in route_counts.items():
                        if counts["total"] > 0:
                            error_rate = counts["errors"] / counts["total"]
                            rows.append((service_name, op, "error_rate", error_rate, ts_val))
                    for (op, ts_val), rate in route_rates.items():
                        rows.append((service_name, op, RATE_METRIC, rate, ts_val))

    now = datetime.now(timezone.utc)
    points, rejected = _metric_points(rows, now)
    k8s_points, k8s_rejected = _k8s_points(k8s_rows, now)
    rejected += k8s_rejected
    # The k8s points first: a request that fails on the second write is resent, and they're stored once
    # on every store, which the other points aren't on Postgres.
    if k8s_points:
        await telemetry_store.write_k8s_metric_points(
            tenant_id, k8s_points, dedup_token=_dedup_token(tenant_id, k8s_points),
        )
    if points:
        await telemetry_store.write_metric_points(tenant_id, points, dedup_token=_dedup_token(tenant_id, points))
    processed = len(points) + len(k8s_points)

    await ingest_stats.record_metrics(count=processed, tenant_id=_key.tenant_id)
    if dropped > 0:
        logger.warning(
            "OTLP /v1/metrics: dropped %d data points (no service.name and no k8s object, a k8s histogram, or a value that isn't finite)",
            dropped,
        )
    logger.info("OTLP /v1/metrics: processed %d data points", processed)
    reasons = [text for count, text in ((rejected, _TOO_OLD), (refused, _NO_TEMPORALITY)) if count]
    rejected += refused
    body: dict = {"data": {"processed": processed, "dropped": dropped, "rejected": rejected}, "error": None}
    if rejected:
        body["partialSuccess"] = {"rejectedDataPoints": rejected, "errorMessage": "; ".join(reasons)}
    return body


_TOO_OLD = "data points older than the raw retention were dropped"
_NO_TEMPORALITY = "sum and histogram points with no aggregation temporality were dropped"


async def _observe_cumulative(tenant_id: str, request: ExportMetricsServiceRequest) -> dict[int, Delta]:
    """Every cumulative monotonic sum and histogram point of the request, by ``id()``: what it stores.

    All of them go to the streams' state in one call, in time order (a stream's points must be), so split
    ingest processes share one state with one Redis round trip a request. A k8s metric (``_on_k8s_path``,
    the same test as the write's) gives only its sums, finite ones: the k8s path drops other values, and
    takes a histogram only from a resource with no ``service.name``, which it drops; a ``k8s.*`` or
    ``container.*`` histogram of a resource with a ``service.name`` is the service's, observed as any. A resource with no ``service.name`` that names no k8s object gives none: its points are
    dropped."""
    found: list[tuple[int, str, StreamPoint]] = []
    for rm in request.resource_metrics:
        service_name = _extract_service_name(rm.resource)
        target, _ = _k8s_target(rm, service_name)
        if not service_name and target is None:
            continue
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                k8s = target is not None and _on_k8s_path(metric, service_name)
                if (
                    not metric.gauge and metric.sum and metric.sum.is_monotonic
                    and metric.sum.aggregation_temporality == AGGREGATION_TEMPORALITY_CUMULATIVE
                ):
                    for dp in metric.sum.data_points:
                        value = dp.as_double if dp.as_double is not None else float(dp.as_int or 0)
                        if k8s and not math.isfinite(value):
                            continue  # dropped on the k8s path, so never a stream's reference
                        found.append((id(dp), stream_id(tenant_id, rm.resource, sm.scope, metric.name, metric.unit, "sum", dp.attributes),
                                      StreamPoint(start=dp.start_time_unix_nano, time=dp.time_unix_nano, value=value)))
                if (
                    not k8s and metric.histogram
                    and metric.histogram.aggregation_temporality == AGGREGATION_TEMPORALITY_CUMULATIVE
                ):
                    for hp in metric.histogram.data_points:
                        found.append((id(hp), stream_id(tenant_id, rm.resource, sm.scope, metric.name, metric.unit, "histogram", hp.attributes),
                                      StreamPoint(
                                          start=hp.start_time_unix_nano, time=hp.time_unix_nano, count=hp.count, sum=hp.sum,
                                          bucket_counts=tuple(hp.bucket_counts), explicit_bounds=tuple(hp.explicit_bounds),
                                      )))
    found.sort(key=lambda item: item[2].time)  # stable: a stream's points keep their order at one time
    observed = await cumulative_streams.observe(tenant_id, [(sid, point) for _, sid, point in found])
    return {key: delta for (key, _, _), delta in zip(found, observed, strict=True)}


def _delta_point(point: OtlpHistogramDataPoint, interval: StreamPoint) -> OtlpHistogramDataPoint:
    """A cumulative histogram point as the DELTA point of its interval: its attributes, the interval's values."""
    return point.model_copy(update={
        "start_time_unix_nano": interval.start, "time_unix_nano": interval.time, "count": interval.count or 0,
        "sum": interval.sum, "bucket_counts": list(interval.bucket_counts),
    })


def _dedup_token(tenant_id: str, points: Sequence[MetricPoint] | Sequence[K8sMetricPoint]) -> str:
    """The same for a batch resent as is (points carry no ids of their own)."""
    digest = hashlib.sha256(tenant_id.encode())
    for point in points:
        digest.update(b"\0" + point.model_dump_json().encode())
    return digest.hexdigest()


def _metric_points(
    rows: list[tuple[str, str, str, float, str]], now: datetime,
) -> tuple[list[MetricPoint], int]:
    """Rows as metric points, and how many were older than the raw retention. Service and operation
    names are cut as span ingest cuts them (capped_name)."""
    oldest = kept_from(settings.retention_raw_days, now)  # None: kept forever
    points: list[MetricPoint] = []
    rejected = 0
    for service_name, operation_name, metric_name, value, ts in rows:
        when = datetime.fromisoformat(ts)
        if oldest is not None and when < oldest:
            rejected += 1
            continue
        points.append(MetricPoint(
            service_name=capped_name(service_name), operation_name=capped_name(operation_name), metric_name=metric_name,
            timestamp=now if when > now + FUTURE_TOLERANCE else when, value=value,
        ))
    return points, rejected


# A k8s data point before its time is checked: the object, its resource, its resource's service.name ("" for none),
# the metric, the point's attributes, its value, and its time (None when it was sent without one).
_K8sRow = tuple[K8sObject, dict[str, str], str, str, dict, float, datetime | None]


def _k8s_rows(
    rm: OtlpResourceMetrics, service_name: str, resource: dict[str, str], deltas: dict[int, Delta],
    rows: list[_K8sRow],
) -> tuple[int, int]:
    """Add the gauge and sum points of a resource's k8s metrics (``_on_k8s_path``) to ``rows``, the metric name
    and attributes as sent, each of the object its metric describes (``k8s_metric_object``: a ``k8s.pod.*``
    metric its pod, though the resource names a container too). A cumulative monotonic sum's point is its
    increase since the stream's previous point (``deltas``), and nothing when it has none (a stream's
    reference, or a late or repeated point), as a service's is; any other sum or gauge point is its value as
    sent. Returns how many were dropped: histogram
    points of a resource with no ``service.name`` (the k8s receivers send none; one with a ``service.name`` is
    the service's, never a k8s metric) and values that aren't finite (NaN or an infinity); and how many were
    refused: monotonic sum points with no aggregation temporality."""
    dropped = refused = 0
    for sm in rm.scope_metrics:
        for metric in sm.metrics:
            target = k8s_metric_object(resource, metric.name) if _on_k8s_path(metric, service_name) else None
            if target is None:
                continue
            if metric.histogram:
                dropped += len(metric.histogram.data_points)
            data_points = metric.gauge.data_points if metric.gauge else metric.sum.data_points if metric.sum else []
            cumulative = False
            if not metric.gauge and metric.sum and metric.sum.is_monotonic:
                temporality = metric.sum.aggregation_temporality
                if temporality == AGGREGATION_TEMPORALITY_UNSPECIFIED:
                    refused += len(data_points)
                    continue
                cumulative = temporality == AGGREGATION_TEMPORALITY_CUMULATIVE
            for dp in data_points:
                value = dp.as_double if dp.as_double is not None else float(dp.as_int or 0)
                if not math.isfinite(value):
                    dropped += 1
                    continue
                if cumulative:  # its increase over the interval since the stream's previous point
                    interval = deltas[id(dp)].interval
                    if interval is None or interval.value is None:
                        continue
                    value = interval.value
                if not math.isfinite(value):
                    dropped += 1
                    continue
                when = datetime.fromtimestamp(dp.time_unix_nano / 1e9, tz=timezone.utc) if dp.time_unix_nano else None
                rows.append((
                    target, resource, service_name, metric.name, read_back_all(flat_attributes(dp.attributes)), value,
                    when,
                ))
    return dropped, refused


def _k8s_points(rows: list[_K8sRow], now: datetime) -> tuple[list[K8sMetricPoint], int]:
    """Rows as k8s metric points, and how many were older than the raw retention. A time past
    FUTURE_TOLERANCE, or none, is now, as for the other points. A point's ``service_name`` is its resource's
    ``service.name`` cut as a service's own metric point's is (capped_name), so the service's reads find it under
    the name they find its own points by; the resource keeps the name as sent."""
    oldest = kept_from(settings.retention_raw_days, now)  # None: kept forever
    points: list[K8sMetricPoint] = []
    rejected = 0
    for target, resource, service_name, metric_name, attributes, value, when in rows:
        if when is not None and oldest is not None and when < oldest:
            rejected += 1
            continue
        points.append(K8sMetricPoint(
            cluster=target.cluster, namespace=target.namespace, object_kind=target.kind, object_name=target.name,
            pod=target.pod, node=target.node, workload_kind=target.workload_kind,
            workload_name=target.workload_name, metric_name=metric_name, attributes=attributes,
            resource_attributes=resource, service_name=capped_name(service_name),
            timestamp=now if when is None or when > now + FUTURE_TOLERANCE else when, value=value,
        ))
    return points, rejected
