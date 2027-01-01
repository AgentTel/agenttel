"""Every ClickHouse query the store runs, as named templates.

Values are server-side parameters (``{name:Type}``), never formatted into the
text. Each template's first predicate is ``tenant_id = {tenant_id:String}``,
and a test fails on any template without it. Table names are constants
filled in once here, so the templates are fixed strings.
"""

from __future__ import annotations

from agenttel_server.platform.telemetry_store.edges import LEAF_NAME_KEYS
from agenttel_server.platform.telemetry_store.series import HOUR, MINUTE, RANK_STEPS

# What an insert sends, and a span read selects after tenant_id. The columns migration 0005 materializes
# are computed by ClickHouse, so they're never sent.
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
K8S_METRIC_POINT_COLUMNS = (
    "tenant_id", "timestamp", "cluster", "namespace", "object_kind", "object_name", "pod", "node",
    "workload_kind", "workload_name", "metric_name", "attributes", "resource_attributes", "value", "service_name",
)
K8S_EVENT_COLUMNS = (
    "tenant_id", "timestamp", "cluster", "namespace", "uid", "object_kind", "object_name", "reason", "type",
    "count", "first_seen", "detail_codes",
)

_SPAN_SELECT = ", ".join(SPAN_COLUMNS[1:])
_LOG_SELECT = ", ".join(LOG_COLUMNS[1:])

# The epoch-aligned step bucket a rollup bucket falls in (series.SeriesPlan.bucket_of).
_STEP_BUCKET = "toDateTime(intDiv(toUInt32(bucket), {step:UInt32}) * {step:UInt32}, 'UTC')"

_SLI_TABLES = {MINUTE: "sli_minute", HOUR: "sli_hour"}

# Only what the keys ask for: a service read whole, else the operations named. A service read
# whole is one row per bucket, under '', beside any of its operations a key names: the reader's
# limit on rows is then about the keys, not about how many operations a service has.
_KEY_FILTER = """service_name IN {services:Array(String)}
          AND (has({whole_services:Array(String)}, service_name) OR operation_name IN {operations:Array(String)})"""
_KEY_OPERATION = """if(has({whole_services:Array(String)}, service_name)
                  AND NOT has({operations:Array(String)}, operation_name), '', operation_name)"""

# A key's entry spans apart from its others, as columns: still one row per bucket, so the reader's
# limit on rows reads as it did. Entry spans are classes 1 (deciding) and 3 (INTERNAL roots). Class 0
# is a row from before migration 0004, whose spans' kinds were never kept: it's read with the entry
# spans (series.py says why).
_ENTRY = "entry_class != 2"
_OTHER = "entry_class = 2"
_COUNTS = f"sumIf(total, {_ENTRY}), sumIf(errors, {_ENTRY}), sumIf(total, {_OTHER}), sumIf(errors, {_OTHER})"
_HISTOGRAMS = f"sumMapIf(latency_buckets, {_ENTRY}), sumMapIf(latency_buckets, {_OTHER})"

SLI_SERIES = {
    resolution: f"""
        SELECT service_name, {_KEY_OPERATION} AS key_operation, {_STEP_BUCKET} AS step_bucket,
               {_COUNTS}, {_HISTOGRAMS}
        FROM {table}
        WHERE tenant_id = {{tenant_id:String}}
          AND {_KEY_FILTER}
          AND bucket >= {{start:DateTime64(6, 'UTC')}} AND bucket < {{end:DateTime64(6, 'UTC')}}
        GROUP BY service_name, key_operation, step_bucket"""
    for resolution, table in _SLI_TABLES.items()
}

# The same rows with no histogram, for a caller that only counts: sumMap over a long range is most
# of what such a read costs, here and in the process that receives it.
SLI_SERIES_COUNTS = {
    resolution: f"""
        SELECT service_name, {_KEY_OPERATION} AS key_operation, {_STEP_BUCKET} AS step_bucket,
               {_COUNTS}
        FROM {table}
        WHERE tenant_id = {{tenant_id:String}}
          AND {_KEY_FILTER}
          AND bucket >= {{start:DateTime64(6, 'UTC')}} AND bucket < {{end:DateTime64(6, 'UTC')}}
        GROUP BY service_name, key_operation, step_bucket"""
    for resolution, table in _SLI_TABLES.items()
}

SLI_WINDOW_COUNTS = {
    resolution: f"""
        SELECT service_name, {_KEY_OPERATION} AS key_operation, {_COUNTS}
        FROM {table}
        WHERE tenant_id = {{tenant_id:String}}
          AND {_KEY_FILTER}
          AND bucket >= {{start:DateTime64(6, 'UTC')}} AND bucket < {{end:DateTime64(6, 'UTC')}}
        GROUP BY service_name, key_operation"""
    for resolution, table in _SLI_TABLES.items()
}

SLI_WINDOW = {
    resolution: f"""
        SELECT service_name, {_KEY_OPERATION} AS key_operation, {_COUNTS}, {_HISTOGRAMS}
        FROM {table}
        WHERE tenant_id = {{tenant_id:String}}
          AND {_KEY_FILTER}
          AND bucket >= {{start:DateTime64(6, 'UTC')}} AND bucket < {{end:DateTime64(6, 'UTC')}}
        GROUP BY service_name, key_operation"""
    for resolution, table in _SLI_TABLES.items()
}

SLI_FIRST = {
    resolution: f"""
        SELECT service_name, operation_name, minOrNullIf(bucket, {_ENTRY}), minOrNullIf(bucket, {_OTHER})
        FROM {table}
        WHERE tenant_id = {{tenant_id:String}}
          AND {_KEY_FILTER}
          AND bucket >= {{start:DateTime64(6, 'UTC')}} AND bucket < {{end:DateTime64(6, 'UTC')}}
        GROUP BY service_name, operation_name"""
    for resolution, table in _SLI_TABLES.items()
}

SLI_LAST = {
    resolution: f"""
        SELECT service_name, operation_name, maxOrNullIf(bucket, {_ENTRY}), maxOrNullIf(bucket, {_OTHER})
        FROM {table}
        WHERE tenant_id = {{tenant_id:String}}
          AND {_KEY_FILTER}
          AND bucket >= {{start:DateTime64(6, 'UTC')}} AND bucket < {{end:DateTime64(6, 'UTC')}}
          AND total > 0
        GROUP BY service_name, operation_name"""
    for resolution, table in _SLI_TABLES.items()
}

# One key's cells by operation (sli_breakdown): its operations ranked over the whole read, each counted by
# the key's rule (only_entries, from store._entry_rule), as series.rank_value ranks them, ties by name. The
# first max_operations keep their name and every other is summed under named = 0, so a service with
# thousands of operations is still at most max_operations + 1 rows a bucket. Ranks compare to a thousandth of
# a request, as series.rank_key does, so a sum added in another order ties as it does there. How many
# operations the read holds is one more scan of the same rows. Plain equality on the key, so each scan stays
# on its sorting key.
_BREAKDOWN_COUNTED = "NOT {only_entries:Bool} OR entry_class != 2"
_BREAKDOWN_RANKS = {
    "errors": f"sumIf(errors, {_BREAKDOWN_COUNTED})",
    "total": f"sumIf(total, {_BREAKDOWN_COUNTED})",
    "slow": "arraySum(mapValues(mapFilter((k, v) -> k > {over_bucket:Int16}, "
            f"sumMapIf(latency_buckets, {_BREAKDOWN_COUNTED}))))",
}
_BREAKDOWN_KEYS = {
    "service": "service_name = {service:String}",
    "operation": "service_name = {service:String} AND operation_name = {operation:String}",
}


def _breakdown(table: str, key: str, rank: str) -> str:
    where = f"""tenant_id = {{tenant_id:String}} AND {key}
              AND bucket >= {{start:DateTime64(6, 'UTC')}} AND bucket < {{end:DateTime64(6, 'UTC')}}"""
    return f"""
        WITH ranked AS (
            SELECT operation_name
            FROM {table}
            WHERE {where}
            GROUP BY operation_name
            ORDER BY floor({rank} * {RANK_STEPS} + 0.5) DESC, operation_name
            LIMIT {{max_operations:UInt32}})
        SELECT operation_name IN (SELECT operation_name FROM ranked) AS named, if(named, operation_name, '') AS op,
               {_STEP_BUCKET} AS step_bucket, {_COUNTS}, {_HISTOGRAMS},
               (SELECT uniqExact(operation_name) FROM {table} WHERE {where}) AS operations
        FROM {table}
        WHERE {where}
        GROUP BY named, op, step_bucket"""


# By (resolution, key shape, rank).
SLI_BREAKDOWN = {
    (resolution, shape, by): _breakdown(table, key, rank)
    for resolution, table in _SLI_TABLES.items()
    for shape, key in _BREAKDOWN_KEYS.items()
    for by, rank in _BREAKDOWN_RANKS.items()
}

# Which operations have had a deciding span lately: what decides what a key counts, whatever range
# is read. Only spans written since migration 0004 are in it. A service read whole is one row, as above.
SLI_ENTRY_OPS = f"""
    SELECT service_name, {_KEY_OPERATION} AS key_operation
    FROM sli_entry_ops
    WHERE tenant_id = {{tenant_id:String}}
      AND {_KEY_FILTER}
    GROUP BY service_name, key_operation
    HAVING max(last_entry) >= {{since:DateTime64(6, 'UTC')}}"""

# The hourly rollup keeps the longest history; a tenant with none gets NULL, not 1970.
HISTORY_START = """
    SELECT minOrNull(bucket)
    FROM sli_hour
    WHERE tenant_id = {tenant_id:String} AND bucket >= {horizon:DateTime64(6, 'UTC')}"""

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

# A span filtered on itself, without reading its trace (find_spans). The key the query names, the whole
# tenant, a service or one operation, is in plain equality, a template each: one operation's spans are then
# a run of the sorting key, and its newest are read from the run's end backwards, stopping once the LIMIT
# is met (EXPLAIN's "Read type: InReverseOrder", tested). The other filters are the rollups' own rules, in
# the columns migration 0005 keeps: an entry span by its class (0004), a slow one by its histogram bucket.
_SPAN_KEYS = {
    "tenant": "",
    "service": "\n          AND service_name = {service:String}",
    "operation": "\n          AND service_name = {service:String} AND operation_name = {operation:String}",
}
_SPAN_FILTERS = """
          AND timestamp >= {start:DateTime64(6, 'UTC')} AND timestamp < {end:DateTime64(6, 'UTC')}
          AND (NOT {entry_only:Bool} OR entry_class IN (1, 3))
          AND (NOT {errors_only:Bool} OR is_error = 1)
          AND ({min_duration_ms:Nullable(Float64)} IS NULL OR duration_ms >= {min_duration_ms:Nullable(Float64)})
          AND ({over_bucket:Nullable(Int16)} IS NULL OR latency_bucket > {over_bucket:Nullable(Int16)})
          AND (NOT {weighted_only:Bool} OR sample_weight > 0)"""

# Two reads. First the newest or slowest spans' keys, from narrow columns: a scan over many matches never
# reads their attribute maps and events. Each key is the span's place in the sorting key (service, operation,
# time) and its ids. Sorted without LIMIT BY, which would sort every match; the store drops a retried batch's
# duplicates from what comes back. Ties on time by trace, then span.
_SPAN_PLACE = "service_name, operation_name, timestamp, trace_id, span_id"
_SPAN_ORDERS = {
    "newest": (_SPAN_PLACE, "timestamp DESC, trace_id DESC, span_id DESC"),
    "slowest": (f"duration_ms, {_SPAN_PLACE}", "duration_ms DESC, timestamp DESC, trace_id DESC, span_id DESC"),
}
FIND_SPAN_KEYS = {
    (order, shape): f"""
        SELECT {columns}
        FROM spans
        WHERE tenant_id = {{tenant_id:String}}{key}{_SPAN_FILTERS}
        ORDER BY {sort}
        LIMIT {{limit:UInt32}}"""
    for order, (columns, sort) in _SPAN_ORDERS.items()
    for shape, key in _SPAN_KEYS.items()
}
# Then those spans' rows, looked up by their places in the sorting key: at most a granule each, wherever in
# the range they are. Slowest first finds spans spread over the range, and a read of the range by trace id
# would read the trace id index for all of it, and every granule its false positives let through. Between the
# oldest and the newest of them, which leaves partitions out for sure; a duplicate once.
FIND_SPAN_ROWS = {
    shape: f"""
        SELECT {_SPAN_SELECT}
        FROM spans
        WHERE tenant_id = {{tenant_id:String}}{key}
          AND timestamp >= {{oldest:DateTime64(6, 'UTC')}} AND timestamp <= {{newest:DateTime64(6, 'UTC')}}
          AND (service_name, operation_name, timestamp) IN {{places:Array(Tuple(String, String, DateTime64(6, 'UTC')))}}
          AND (trace_id, span_id) IN {{spans:Array(Tuple(String, String))}}
        LIMIT 1 BY trace_id, span_id"""
    for shape, key in _SPAN_KEYS.items()
}

# count_spans: the same spans, every row as the rollups counted it, the scan stopping at {cap} rows. Counted,
# or counted by the status columns migration 0005 keeps (0 is no HTTP code, -1 no gRPC code).
COUNT_SPANS = {
    shape: f"""
        SELECT count(), sum(sample_weight), max(sample_weight)
        FROM (
            SELECT sample_weight
            FROM spans
            WHERE tenant_id = {{tenant_id:String}}{key}{_SPAN_FILTERS}
            LIMIT {{cap:UInt32}})"""
    for shape, key in _SPAN_KEYS.items()
}
COUNT_SPANS_BY_STATUS = {
    shape: f"""
        SELECT http_status, grpc_status, count(), sum(sample_weight), max(sample_weight)
        FROM (
            SELECT http_status, grpc_status, sample_weight
            FROM spans
            WHERE tenant_id = {{tenant_id:String}}{key}{_SPAN_FILTERS}
            LIMIT {{cap:UInt32}})
        GROUP BY http_status, grpc_status"""
    for shape, key in _SPAN_KEYS.items()
}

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

# Minute resolution reads raw points, a service's own and its k8s points (its operation ''); hourly reads the
# hourly rollup, which migration 0006's view fills from the k8s points too.
METRIC_SERIES = {
    MINUTE: """
        SELECT toDateTime(intDiv(toUInt32(toStartOfMinute(timestamp)), {step:UInt32}) * {step:UInt32}, 'UTC') AS b,
               count(), sum(value), min(value), max(value)
        FROM (
            SELECT timestamp, value
            FROM metric_points
            WHERE tenant_id = {tenant_id:String} AND service_name = {service:String}
              AND metric_name = {metric:String}
              AND ({operation:Nullable(String)} IS NULL OR operation_name = {operation:Nullable(String)})
              AND toStartOfMinute(timestamp) >= {start:DateTime64(6, 'UTC')}
              AND toStartOfMinute(timestamp) < {end:DateTime64(6, 'UTC')}
            UNION ALL
            SELECT timestamp, value
            FROM k8s_metric_points
            WHERE tenant_id = {tenant_id:String} AND service_name = {service:String} AND service_name != ''
              AND metric_name = {metric:String}
              AND ({operation:Nullable(String)} IS NULL OR {operation:Nullable(String)} = '')
              AND toStartOfMinute(timestamp) >= {start:DateTime64(6, 'UTC')}
              AND toStartOfMinute(timestamp) < {end:DateTime64(6, 'UTC')}
        )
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

# Each k8s series in a range (k8s_metric_values): its count, first, last, min, max and sum; first is the lowest
# value among its oldest points, last the highest among its newest, and the node, workload and resource are the last point's. Ordered by the series'
# columns, each in byte order; the store asks one series more than its limit, to say the read was capped.
K8S_METRIC_VALUES = """
    SELECT cluster, namespace, object_kind, object_name, pod, metric_name, attributes,
           count(), argMin(value, (timestamp, value)), argMax(value, (timestamp, value)), min(value), max(value),
           sum(value), min(timestamp), max(timestamp),
           argMax(node, (timestamp, value)), argMax(workload_kind, (timestamp, value)),
           argMax(workload_name, (timestamp, value)), argMax(resource_attributes, (timestamp, value))
    FROM k8s_metric_points
    WHERE tenant_id = {tenant_id:String}
      AND timestamp >= {start:DateTime64(6, 'UTC')} AND timestamp < {end:DateTime64(6, 'UTC')}
      AND ({namespace:Nullable(String)} IS NULL OR namespace = {namespace:Nullable(String)})
      AND ({object_kind:Nullable(String)} IS NULL OR object_kind = {object_kind:Nullable(String)})
      AND ({workload_kind:Nullable(String)} IS NULL
           OR (workload_kind = {workload_kind:Nullable(String)} AND workload_name = {workload_name:Nullable(String)}))
      AND (empty({metrics:Array(String)}) OR has({metrics:Array(String)}, metric_name))
    GROUP BY cluster, namespace, object_kind, object_name, pod, metric_name, attributes
    ORDER BY cluster, namespace, object_kind, object_name, pod, metric_name, attributes
    LIMIT {limit:UInt32}"""

# Each k8s event (cluster, uid) observed in a range, as its newest observation there (of two at one time, the
# higher count, then the higher of the other columns in the order TelemetryStore.k8s_events gives, the detail codes
# joined by "," last) with its detail codes, and the earliest first time among those observations, the filters
# applied to each observation. Newest first, then uid and cluster descending.
K8S_EVENTS = """
    SELECT cluster, uid,
           argMax(tuple(namespace, object_kind, object_name, reason, type, count, detail_codes),
                  (timestamp, count, type, reason, namespace, object_kind, object_name,
                   arrayStringConcat(detail_codes, ','))),
           max(timestamp) AS seen, min(first_seen)
    FROM k8s_events
    WHERE tenant_id = {tenant_id:String}
      AND timestamp >= {start:DateTime64(6, 'UTC')} AND timestamp < {end:DateTime64(6, 'UTC')}
      AND ({namespace:Nullable(String)} IS NULL OR namespace = {namespace:Nullable(String)})
      AND ({object_kind:Nullable(String)} IS NULL OR object_kind = {object_kind:Nullable(String)})
      AND ({object_name:Nullable(String)} IS NULL OR object_name = {object_name:Nullable(String)})
      AND (empty({reasons:Array(String)}) OR has({reasons:Array(String)}, reason))
      AND (NOT {warnings_only:Bool} OR type = 'Warning')
    GROUP BY cluster, uid
    ORDER BY seen DESC, uid DESC, cluster DESC
    LIMIT {limit:UInt32}"""

# Each (service, cluster, namespace, workload) the spans named since a time, from the service_workloads view
# (migration 0008), with the newest of those spans' ends. Rows before ``since`` can't hold a newer time, so
# they're left out before grouping.
SERVICE_WORKLOADS = """
    SELECT service_name, cluster, namespace, workload_kind, workload_name, max(last_seen) AS seen
    FROM service_workloads
    WHERE tenant_id = {tenant_id:String} AND last_seen >= {since:DateTime64(6, 'UTC')}
    GROUP BY service_name, cluster, namespace, workload_kind, workload_name
    ORDER BY service_name, cluster, namespace, workload_kind, workload_name"""

# The k8s points in a range, in a cluster and namespace when they're given: the rows a k8s read groups.
_K8S_POINTS_IN = """tenant_id = {tenant_id:String}
      AND timestamp >= {start:DateTime64(6, 'UTC')} AND timestamp < {end:DateTime64(6, 'UTC')}
      AND ({cluster:Nullable(String)} IS NULL OR cluster = {cluster:Nullable(String)})
      AND ({namespace:Nullable(String)} IS NULL OR namespace = {namespace:Nullable(String)})"""

# What the k8s points in a range say about owners (k8s.OwnerFact), one row per distinct value.
K8S_OWNER_FACTS = f"""
    SELECT DISTINCT cluster, namespace, resource_attributes['k8s.replicaset.name'] AS replicaset, workload_kind,
           workload_name, pod != '' AS in_pod, if(object_kind = 'deployment', object_name, '') AS deployment
    FROM k8s_metric_points
    WHERE {_K8S_POINTS_IN}"""

# The clusters whose pods' points name a Deployment in a range: where the Collector names pods' Deployments.
K8S_DEPLOYMENT_CLUSTERS = """
    SELECT DISTINCT cluster
    FROM k8s_metric_points
    WHERE tenant_id = {tenant_id:String}
      AND timestamp >= {start:DateTime64(6, 'UTC')} AND timestamp < {end:DateTime64(6, 'UTC')}
      AND pod != '' AND workload_kind = 'deployment'"""

# Each pod the k8s points in a range name (k8s.PodSeen): its newest point's workload, ReplicaSet, uid and node (of
# several at one time, the greatest of those, in that order), its oldest and newest times.
K8S_PODS = f"""
    SELECT cluster, namespace, pod,
           argMax(tuple(wk, wn, rs, uid, nd), tuple(timestamp, wk, wn, rs, uid, nd)), min(timestamp), max(timestamp)
    FROM (
        SELECT cluster, namespace, pod, toString(workload_kind) AS wk, toString(workload_name) AS wn,
               resource_attributes['k8s.replicaset.name'] AS rs, resource_attributes['k8s.pod.uid'] AS uid,
               toString(node) AS nd, timestamp
        FROM k8s_metric_points
        WHERE {_K8S_POINTS_IN} AND pod != ''
          AND (empty({{pods:Array(String)}}) OR pod IN {{pods:Array(String)}})
    )
    GROUP BY cluster, namespace, pod"""

# The ReplicaSets a namespace's events in a range name, whose names start as a Deployment's do.
K8S_REPLICASET_EVENT_NAMES = """
    SELECT DISTINCT object_name
    FROM k8s_events
    WHERE tenant_id = {tenant_id:String}
      AND timestamp >= {start:DateTime64(6, 'UTC')} AND timestamp < {end:DateTime64(6, 'UTC')}
      AND cluster = {cluster:String} AND namespace = {namespace:String} AND object_kind = 'replicaset'
      AND startsWith(object_name, {prefix:String})"""

# The events that can be a workload's (k8s_workload_events), each read as K8S_EVENTS reads it, with no limit: the
# rule runs on them first. Objects of the kinds named, by name or, for a Deployment's ReplicaSets and pods, by the
# start of their names. A long list of names goes in runs (store._runs): an event is in one run only, or in each
# that takes it by the start of its name, and the store keeps it once.
K8S_WORKLOAD_EVENTS = """
    SELECT cluster, uid,
           argMax(tuple(namespace, object_kind, object_name, reason, type, count, detail_codes),
                  (timestamp, count, type, reason, namespace, object_kind, object_name,
                   arrayStringConcat(detail_codes, ','))),
           max(timestamp) AS seen, min(first_seen)
    FROM k8s_events
    WHERE tenant_id = {tenant_id:String}
      AND timestamp >= {start:DateTime64(6, 'UTC')} AND timestamp < {end:DateTime64(6, 'UTC')}
      AND cluster = {cluster:String} AND namespace = {namespace:String}
      AND object_kind IN {kinds:Array(String)}
      AND (object_name IN {names:Array(String)}
           OR ({prefix:String} != '' AND object_kind IN ('pod', 'replicaset')
               AND startsWith(object_name, {prefix:String}))
           OR (object_kind = 'pod' AND arrayExists(b -> startsWith(object_name, b), {pod_bases:Array(String)})))
      AND (empty({reasons:Array(String)}) OR has({reasons:Array(String)}, reason))
      AND (NOT {warnings_only:Bool} OR type = 'Warning')
    GROUP BY cluster, uid"""

_K8S_SERIES_FILTER = f"""{_K8S_POINTS_IN}
      AND ({{object_kind:Nullable(String)}} IS NULL OR object_kind = {{object_kind:Nullable(String)}})
      AND ({{object_name:Nullable(String)}} IS NULL OR object_name = {{object_name:Nullable(String)}})
      AND (empty({{metrics:Array(String)}}) OR has({{metrics:Array(String)}}, metric_name))"""

# Each k8s series in a range (k8s_metric_series), with its newest point's workload (the highest value's, then the
# greatest workload, at one time).
K8S_SERIES_KEYS = f"""
    SELECT cluster, namespace, object_kind, object_name, pod, metric_name, attributes,
           argMax(tuple(toString(workload_kind), toString(workload_name)),
                  tuple(timestamp, value, toString(workload_kind), toString(workload_name)))
    FROM k8s_metric_points
    WHERE {_K8S_SERIES_FILTER}
    GROUP BY cluster, namespace, object_kind, object_name, pod, metric_name, attributes"""

# The chosen series' buckets: a step of whole minutes from the epoch (toStartOfInterval counts a MINUTE interval
# from 1970-01-01 00:00:00, an HOUR one from each day's midnight), each bucket's count, sum, min, max and last (the
# highest value among its newest points).
K8S_SERIES_BUCKETS = f"""
    SELECT cluster, namespace, object_kind, object_name, pod, metric_name, attributes,
           toStartOfInterval(timestamp, toIntervalMinute({{minutes:UInt32}})) AS at,
           count(), sum(value), min(value), max(value), argMax(value, (timestamp, value))
    FROM k8s_metric_points
    WHERE {_K8S_SERIES_FILTER}
      AND (toString(cluster), toString(namespace), toString(object_kind), object_name, pod, toString(metric_name),
           attributes) IN {{keys:Array(Tuple(String, String, String, String, String, String, String))}}
    GROUP BY cluster, namespace, object_kind, object_name, pod, metric_name, attributes, at"""

# The services' spans in a range that name no cluster, by the resource keys their place is read from (k8s.SPAN_PLACE_KEYS),
# with the newest end: the primary key's tenant and service narrow the read.
SPAN_PLACES = """
    SELECT service_name, arrayMap(k -> resource_attributes[k], {keys:Array(String)}) AS place, max(timestamp)
    FROM spans
    WHERE tenant_id = {tenant_id:String} AND service_name IN {services:Array(String)}
      AND timestamp >= {start:DateTime64(6, 'UTC')} AND timestamp < {end:DateTime64(6, 'UTC')}
      AND resource_attributes['k8s.cluster.name'] = ''
    GROUP BY service_name, place"""

# Each cluster uid's and pod uid's cluster: its newest k8s point's in the namespaces (of two at one time, the greatest
# name).
UID_CLUSTERS = """
    SELECT 'cluster' AS key, resource_attributes['k8s.cluster.uid'] AS uid, argMax(cluster, (timestamp, cluster))
    FROM k8s_metric_points
    WHERE tenant_id = {tenant_id:String} AND namespace IN {namespaces:Array(String)}
      AND timestamp >= {start:DateTime64(6, 'UTC')} AND timestamp < {end:DateTime64(6, 'UTC')}
      AND resource_attributes['k8s.cluster.uid'] IN {cluster_uids:Array(String)}
    GROUP BY uid
    UNION ALL
    SELECT 'pod' AS key, resource_attributes['k8s.pod.uid'] AS uid, argMax(cluster, (timestamp, cluster))
    FROM k8s_metric_points
    WHERE tenant_id = {tenant_id:String} AND namespace IN {namespaces:Array(String)}
      AND timestamp >= {start:DateTime64(6, 'UTC')} AND timestamp < {end:DateTime64(6, 'UTC')}
      AND resource_attributes['k8s.pod.uid'] IN {pod_uids:Array(String)}
    GROUP BY uid"""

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

# A service's k8s points are its operation '': the newest of both tables' points wins.
LATEST_METRIC_VALUES = """
    SELECT service_name, operation_name, metric_name, argMax(value, timestamp)
    FROM (
        SELECT service_name, operation_name, metric_name, value, timestamp
        FROM metric_points
        WHERE tenant_id = {tenant_id:String} AND timestamp >= {since:DateTime64(6, 'UTC')}
        UNION ALL
        SELECT service_name, '' AS operation_name, metric_name, value, timestamp
        FROM k8s_metric_points
        WHERE tenant_id = {tenant_id:String} AND service_name != '' AND timestamp >= {since:DateTime64(6, 'UTC')}
    )
    GROUP BY service_name, operation_name, metric_name"""

# delete_tenant: a lightweight delete per table (admin only).
TENANT_TABLES = (
    "spans", "logs", "metric_points", "sli_minute", "sli_hour", "sli_entry_ops", "op_latest", "metric_points_hour",
    "k8s_metric_points", "k8s_events", "service_workloads",
)
DELETE_TENANT = {
    table: f"DELETE FROM {table} WHERE tenant_id = {{tenant_id:String}}" for table in TENANT_TABLES
}


# Service edges (the rule in edges.py) without a join: client spans keyed by their
# span id and server spans by their parent id meet in one GROUP BY per (trace, link), which
# spills to disk like any big GROUP BY for the reader. Then one row per edge and kind; the
# store adds a target's kinds together. The leaf name is edges.leaf() in SQL.
_LEAF_NAME = "multiIf(" + ", ".join(
    f"attributes_string['{key}'] != '', attributes_string['{key}']" for key in LEAF_NAME_KEYS
) + ", '')"
_LEAF_KIND = (
    "multiIf(attributes_string['db.system'] != '', 'database', "
    "attributes_string['messaging.system'] != '', 'messaging', 'external')"
)
SERVICE_EDGES = f"""
    SELECT source, if(callee != '', callee, leaf) AS target, if(callee != '', 'service', leaf_kind) AS kind,
           sum(weight) AS calls, sumIf(weight, failed = 1) AS errors,
           sumMap(map(agenttel_latency_bucket(duration), weight)) AS latency
    FROM (
        SELECT anyIf(service_name, side = 1) AS source, anyIf(service_name, side = 2) AS callee,
               anyIf(sample_weight, side = 1) AS weight, anyIf(duration_ms, side = 1) AS duration,
               max(is_error) AS failed, anyIf(leaf, side = 1) AS leaf, anyIf(leaf_kind, side = 1) AS leaf_kind
        FROM (
            SELECT trace_id, span_id AS link, toUInt8(1) AS side, service_name, sample_weight, duration_ms,
                   is_error, {_LEAF_NAME} AS leaf, {_LEAF_KIND} AS leaf_kind
            FROM spans
            WHERE tenant_id = {{tenant_id:String}}
              AND timestamp >= {{start:DateTime64(6, 'UTC')}} AND timestamp < {{end:DateTime64(6, 'UTC')}}
              AND span_kind IN ('CLIENT', 'PRODUCER')
            UNION ALL
            SELECT trace_id, parent_span_id AS link, toUInt8(2) AS side, service_name,
                   toFloat64(0) AS sample_weight, toFloat64(0) AS duration_ms, is_error, '' AS leaf, '' AS leaf_kind
            FROM spans
            WHERE tenant_id = {{tenant_id:String}}
              AND timestamp >= {{child_start:DateTime64(6, 'UTC')}} AND timestamp < {{end:DateTime64(6, 'UTC')}}
              AND span_kind IN ('SERVER', 'CONSUMER') AND parent_span_id != ''
        )
        GROUP BY trace_id, link
        HAVING countIf(side = 1) > 0
    )
    WHERE callee != source AND (callee != '' OR leaf != '')
    GROUP BY source, target, kind
    ORDER BY calls DESC
    LIMIT {{limit:UInt32}}"""


def all_templates() -> dict[str, str]:
    """Every template by name, for the static checks."""
    templates = {
        "HISTORY_START": HISTORY_START,
        "SLI_ENTRY_OPS": SLI_ENTRY_OPS,
        "GET_TRACE": GET_TRACE,
        "FIND_TRACE_IDS": FIND_TRACE_IDS,
        "TRACE_SPANS": TRACE_SPANS,
        "SEARCH_LOGS": SEARCH_LOGS,
        "OPERATION_TOTALS": OPERATION_TOTALS,
        "OPERATION_LATEST": OPERATION_LATEST,
        "LATEST_METRIC_VALUES": LATEST_METRIC_VALUES,
        "K8S_METRIC_VALUES": K8S_METRIC_VALUES,
        "K8S_EVENTS": K8S_EVENTS,
        "SERVICE_WORKLOADS": SERVICE_WORKLOADS,
        "K8S_OWNER_FACTS": K8S_OWNER_FACTS,
        "K8S_DEPLOYMENT_CLUSTERS": K8S_DEPLOYMENT_CLUSTERS,
        "K8S_PODS": K8S_PODS,
        "K8S_REPLICASET_EVENT_NAMES": K8S_REPLICASET_EVENT_NAMES,
        "K8S_WORKLOAD_EVENTS": K8S_WORKLOAD_EVENTS,
        "K8S_SERIES_KEYS": K8S_SERIES_KEYS,
        "K8S_SERIES_BUCKETS": K8S_SERIES_BUCKETS,
        "SPAN_PLACES": SPAN_PLACES,
        "UID_CLUSTERS": UID_CLUSTERS,
        "SERVICE_EDGES": SERVICE_EDGES,
    }
    for (order, shape), sql in FIND_SPAN_KEYS.items():
        templates[f"FIND_SPAN_KEYS[{order}, {shape}]"] = sql
    for shape, sql in FIND_SPAN_ROWS.items():
        templates[f"FIND_SPAN_ROWS[{shape}]"] = sql
    for shape, sql in COUNT_SPANS.items():
        templates[f"COUNT_SPANS[{shape}]"] = sql
    for shape, sql in COUNT_SPANS_BY_STATUS.items():
        templates[f"COUNT_SPANS_BY_STATUS[{shape}]"] = sql
    for resolution, sql in SLI_SERIES.items():
        templates[f"SLI_SERIES[{resolution}]"] = sql
    for resolution, sql in SLI_SERIES_COUNTS.items():
        templates[f"SLI_SERIES_COUNTS[{resolution}]"] = sql
    for (resolution, shape, by), sql in SLI_BREAKDOWN.items():
        templates[f"SLI_BREAKDOWN[{resolution}, {shape}, {by}]"] = sql
    for resolution, sql in SLI_WINDOW.items():
        templates[f"SLI_WINDOW[{resolution}]"] = sql
    for resolution, sql in SLI_WINDOW_COUNTS.items():
        templates[f"SLI_WINDOW_COUNTS[{resolution}]"] = sql
    for resolution, sql in SLI_FIRST.items():
        templates[f"SLI_FIRST[{resolution}]"] = sql
    for resolution, sql in SLI_LAST.items():
        templates[f"SLI_LAST[{resolution}]"] = sql
    for resolution, sql in METRIC_SERIES.items():
        templates[f"METRIC_SERIES[{resolution}]"] = sql
    for table, sql in DELETE_TENANT.items():
        templates[f"DELETE_TENANT[{table}]"] = sql
    return templates
