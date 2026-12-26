"""OTLP metrics ingestion endpoint.

Receives ``ExportMetricsServiceRequest`` payloads, extracts numeric data
points from gauge, sum, and histogram metrics, and writes them through the
telemetry store. The worker's derive pass puts each metric's latest value in
the ``metrics`` snapshot; ingest writes no control-plane state.

An operation's figures from a histogram (requests a minute, p50, p99, mean, error
rate) come only from a DELTA point, of its own interval (``holds_own_interval``). A
CUMULATIVE point's count, the app's running total, is no rate, and was once stored
as one: the Operations page read it, and the figure grew for as long as the app ran.
Its percentiles and failed share are the app's whole life's, so they're left out too.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Sequence
from datetime import datetime, timezone

from fastapi import APIRouter, Depends

from agenttel_server.api.otlp_codec import PROTOBUF_BODY_DOC, OtlpRoute
from agenttel_server.config import settings
from agenttel_server.middleware.ingest_auth import IngestionContext, verify_ingest_api_key
from agenttel_server.models.otlp import (
    ExportMetricsServiceRequest,
    OtlpKeyValue,
    OtlpResource,
    OtlpResourceMetrics,
)
from agenttel_server.models.service import capped_name
from agenttel_server.models.telemetry_store import MetricPoint, kept_from
from agenttel_server.platform.context import get_tenant_id
from agenttel_server.platform.ingest_stats import ingest_stats
from agenttel_server.platform.metrics import STANDARD_METRICS, normalize_metric_name
from agenttel_server.platform.telemetry.span_records import FUTURE_TOLERANCE
from agenttel_server.platform.telemetry_store import telemetry_store

logger = logging.getLogger(__name__)

# OtlpRoute lets the OTLP route below take protobuf and gzip bodies as well as JSON.
router = APIRouter(route_class=OtlpRoute)

# Attribute keys we extract from data points to derive operation/status grouping
_ROUTE_KEYS = ("http.route", "url.path", "http.target")
_STATUS_KEY = "http.response.status_code"
_METHOD_KEY = "http.request.method"

# OTLP AggregationTemporality (opentelemetry/proto/metrics/v1/metrics.proto)
AGGREGATION_TEMPORALITY_DELTA = 1
# The standard name a request duration histogram's count is stored under: requests a minute.
RATE_METRIC = "throughput_rpm"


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
    point (the OpenTelemetry SDKs' default) holds everything since its start, the app's whole life,
    so no figure of the period comes from it alone: per the OpenTelemetry data model the period's
    are the difference between two points of the same series, which one point at ingest doesn't have.
    Nor does a point with no interval, or with no temporality given. The operation's figures shown
    are its spans' own (server_values: the ``computed_*`` values first)."""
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
    rows: list[tuple[str, str, str, float, str]] = []

    for rm in request.resource_metrics:
        service_name = _extract_service_name(rm.resource)
        if not service_name:
            dropped += _count_data_points(rm)
            continue
        for sm in rm.scope_metrics:
            for metric in sm.metrics:
                data_points = []
                if metric.gauge:
                    data_points = metric.gauge.data_points
                elif metric.sum:
                    data_points = metric.sum.data_points

                # Check if unit is seconds and target metric normalizes to _ms
                is_seconds = metric.unit == "s"

                for dp in data_points:
                    value = dp.as_double if dp.as_double is not None else float(dp.as_int or 0)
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
                    # Accumulate per-route counts for error_rate derivation
                    # key: (op_name, ts) → {total: int, errors: int}
                    route_counts: dict[tuple[str, str], dict[str, int]] = {}
                    # Requests a minute per route, from every status code's point (request_rate)
                    route_rates: dict[tuple[str, str], float] = {}

                    for hp in metric.histogram.data_points:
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

    points, rejected = _metric_points(rows, datetime.now(timezone.utc))
    if points:
        tenant_id = get_tenant_id()
        await telemetry_store.write_metric_points(tenant_id, points, dedup_token=_dedup_token(tenant_id, points))
    processed = len(points)

    await ingest_stats.record_metrics(count=processed, tenant_id=_key.tenant_id)
    if dropped > 0:
        logger.warning(
            "OTLP /v1/metrics: dropped %d data points (no service.name; infra metrics not supported)",
            dropped,
        )
    logger.info("OTLP /v1/metrics: processed %d data points", processed)
    body: dict = {"data": {"processed": processed, "dropped": dropped, "rejected": rejected}, "error": None}
    if rejected:
        body["partialSuccess"] = {
            "rejectedDataPoints": rejected,
            "errorMessage": "data points older than the raw retention were dropped",
        }
    return body


def _dedup_token(tenant_id: str, points: Sequence[MetricPoint]) -> str:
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
