"""Every ClickHouse query the store runs, as named templates (spec §6.2).

Values are server-side parameters (``{name:Type}``), never formatted into the
text. Each template's first predicate is ``tenant_id = {tenant_id:String}``,
and a test fails on any template without it. Table names are constants
filled in once here, so the templates are fixed strings.
"""

from __future__ import annotations

from agenttel_server.platform.telemetry_store.series import HOUR, MINUTE

SPAN_COLUMNS = (
    "tenant_id", "timestamp", "start_time", "trace_id", "span_id", "parent_span_id",
    "service_name", "operation_name", "span_kind", "status_code", "is_error", "status_message",
    "duration_ms", "sample_weight", "attributes_string", "attributes_number", "attributes_bool",
    "resource_attributes", "events",
)
LOG_COLUMNS = (
    "tenant_id", "timestamp", "service_name", "severity_text", "severity_number", "trace_id",
    "span_id", "event_type", "body", "attributes_string", "attributes_number", "attributes_bool",
    "resource_attributes",
)
METRIC_POINT_COLUMNS = ("tenant_id", "service_name", "operation_name", "metric_name", "timestamp", "value")

_SPAN_SELECT = ", ".join(SPAN_COLUMNS[1:])
_LOG_SELECT = ", ".join(LOG_COLUMNS[1:])

# The epoch-aligned step bucket a rollup bucket falls in (series.SeriesPlan.bucket_of).
_STEP_BUCKET = "toDateTime(intDiv(toUInt32(bucket), {step:UInt32}) * {step:UInt32}, 'UTC')"

_SLI_TABLES = {MINUTE: "sli_minute", HOUR: "sli_hour"}

SLI_SERIES = {
    resolution: f"""
        SELECT service_name, operation_name, {_STEP_BUCKET} AS step_bucket,
               sum(total), sum(errors), sumMap(latency_buckets)
        FROM {table}
        WHERE tenant_id = {{tenant_id:String}}
          AND service_name IN {{services:Array(String)}}
          AND bucket >= {{start:DateTime64(6, 'UTC')}} AND bucket < {{end:DateTime64(6, 'UTC')}}
        GROUP BY service_name, operation_name, step_bucket"""
    for resolution, table in _SLI_TABLES.items()
}

SLI_WINDOW = {
    resolution: f"""
        SELECT service_name, operation_name, sum(total), sum(errors), sumMap(latency_buckets)
        FROM {table}
        WHERE tenant_id = {{tenant_id:String}}
          AND service_name IN {{services:Array(String)}}
          AND bucket >= {{start:DateTime64(6, 'UTC')}} AND bucket < {{end:DateTime64(6, 'UTC')}}
        GROUP BY service_name, operation_name"""
    for resolution, table in _SLI_TABLES.items()
}

# Duplicates from retried batches that slipped past dedup: one row per span id.
GET_TRACE = f"""
    SELECT {_SPAN_SELECT}
    FROM spans
    WHERE tenant_id = {{tenant_id:String}} AND trace_id = {{trace_id:String}}
      AND timestamp >= {{horizon:DateTime64(6, 'UTC')}}
    ORDER BY start_time, span_id
    LIMIT 1 BY span_id"""

# Pick the traces first (filters on the whole trace), then load only their spans.
# Both read [start, end): a trace that crosses the window's edge is summarized from its
# spans inside the window (as the other stores do); get_trace returns all of it.
FIND_TRACE_IDS = """
    SELECT trace_id
    FROM spans
    WHERE tenant_id = {tenant_id:String}
      AND timestamp >= {start:DateTime64(6, 'UTC')} AND timestamp < {end:DateTime64(6, 'UTC')}
    GROUP BY trace_id
    HAVING ({service:Nullable(String)} IS NULL OR countIf(service_name = {service:Nullable(String)}) > 0)
       AND (NOT {errors_only:Bool} OR max(is_error) = 1)
       AND ({min_duration_ms:Nullable(Float64)} IS NULL
            OR dateDiff('microsecond', min(start_time), max(timestamp)) / 1000.0 >= {min_duration_ms:Nullable(Float64)})
    ORDER BY min(start_time) DESC, trace_id DESC
    LIMIT {limit:UInt32}"""

TRACE_SPANS = f"""
    SELECT {_SPAN_SELECT}
    FROM spans
    WHERE tenant_id = {{tenant_id:String}} AND trace_id IN {{trace_ids:Array(String)}}
      AND timestamp >= {{start:DateTime64(6, 'UTC')}} AND timestamp < {{end:DateTime64(6, 'UTC')}}
    LIMIT 1 BY trace_id, span_id"""

SEARCH_LOGS = f"""
    SELECT {_LOG_SELECT}
    FROM logs
    WHERE tenant_id = {{tenant_id:String}}
      AND timestamp >= {{start:DateTime64(6, 'UTC')}} AND timestamp < {{end:DateTime64(6, 'UTC')}}
      AND ({{service:Nullable(String)}} IS NULL OR service_name = {{service:Nullable(String)}})
      AND ({{trace_id:Nullable(String)}} IS NULL OR trace_id = {{trace_id:Nullable(String)}})
      AND ({{min_severity:Nullable(UInt8)}} IS NULL OR severity_number >= {{min_severity:Nullable(UInt8)}})
      AND ({{text:Nullable(String)}} IS NULL OR positionCaseInsensitiveUTF8(body, {{text:Nullable(String)}}) > 0)
    ORDER BY timestamp DESC
    LIMIT {{limit:UInt32}}"""

# Minute resolution reads raw points; hourly reads the hourly rollup.
METRIC_SERIES = {
    MINUTE: """
        SELECT toDateTime(intDiv(toUInt32(toStartOfMinute(timestamp)), {step:UInt32}) * {step:UInt32}, 'UTC') AS b,
               count(), sum(value), min(value), max(value)
        FROM metric_points
        WHERE tenant_id = {tenant_id:String} AND service_name = {service:String}
          AND metric_name = {metric:String}
          AND ({operation:Nullable(String)} IS NULL OR operation_name = {operation:Nullable(String)})
          AND toStartOfMinute(timestamp) >= {start:DateTime64(6, 'UTC')}
          AND toStartOfMinute(timestamp) < {end:DateTime64(6, 'UTC')}
        GROUP BY b ORDER BY b""",
    HOUR: f"""
        SELECT {_STEP_BUCKET} AS b, sum(count), sum(sum), min(min), max(max)
        FROM metric_points_hour
        WHERE tenant_id = {{tenant_id:String}} AND service_name = {{service:String}}
          AND metric_name = {{metric:String}}
          AND ({{operation:Nullable(String)}} IS NULL OR operation_name = {{operation:Nullable(String)}})
          AND bucket >= {{start:DateTime64(6, 'UTC')}} AND bucket < {{end:DateTime64(6, 'UTC')}}
        GROUP BY b ORDER BY b""",
}

# operation_activity: counts and last seen from the minute rollup, latest values from op_latest.
OPERATION_TOTALS = """
    SELECT service_name, operation_name, sum(total), max(last_seen)
    FROM sli_minute
    WHERE tenant_id = {tenant_id:String} AND bucket >= {since:DateTime64(6, 'UTC')}
    GROUP BY service_name, operation_name"""

OPERATION_LATEST = """
    SELECT service_name, operation_name, key, value_type, argMaxMerge(latest), max(last_seen) AS seen
    FROM op_latest
    WHERE tenant_id = {tenant_id:String}
    GROUP BY service_name, operation_name, key, value_type
    HAVING seen >= {since:DateTime64(6, 'UTC')}"""

LATEST_METRIC_VALUES = """
    SELECT service_name, operation_name, metric_name, argMax(value, timestamp)
    FROM metric_points
    WHERE tenant_id = {tenant_id:String} AND timestamp >= {since:DateTime64(6, 'UTC')}
    GROUP BY service_name, operation_name, metric_name"""

# delete_tenant: a lightweight delete per table (admin only).
TENANT_TABLES = (
    "spans", "logs", "metric_points", "sli_minute", "sli_hour", "op_latest", "metric_points_hour",
)
DELETE_TENANT = {
    table: f"DELETE FROM {table} WHERE tenant_id = {{tenant_id:String}}" for table in TENANT_TABLES
}


def all_templates() -> dict[str, str]:
    """Every template by name, for the static checks."""
    templates = {
        "GET_TRACE": GET_TRACE,
        "FIND_TRACE_IDS": FIND_TRACE_IDS,
        "TRACE_SPANS": TRACE_SPANS,
        "SEARCH_LOGS": SEARCH_LOGS,
        "OPERATION_TOTALS": OPERATION_TOTALS,
        "OPERATION_LATEST": OPERATION_LATEST,
        "LATEST_METRIC_VALUES": LATEST_METRIC_VALUES,
    }
    for resolution, sql in SLI_SERIES.items():
        templates[f"SLI_SERIES[{resolution}]"] = sql
    for resolution, sql in SLI_WINDOW.items():
        templates[f"SLI_WINDOW[{resolution}]"] = sql
    for resolution, sql in METRIC_SERIES.items():
        templates[f"METRIC_SERIES[{resolution}]"] = sql
    for table, sql in DELETE_TENANT.items():
        templates[f"DELETE_TENANT[{table}]"] = sql
    return templates
