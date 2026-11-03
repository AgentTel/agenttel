-- 0001: telemetry tables, rollups and the views that feed them.
--
--   spans ──┬─▶ sli_minute_mv ─▶ sli_minute   (90 days)   totals, errors, latency histogram, last seen
--           ├─▶ sli_hour_mv ───▶ sli_hour     (395 days)
--           └─▶ op_latest_mv ──▶ op_latest    (7 days)    newest derive-prefix attribute per operation
--   logs                                      (30 days)
--   metric_points ─▶ metric_points_hour_mv ─▶ metric_points_hour (395 days)
--
-- Rules for these tables: every view writes as its definer, so the
-- ingest user needs INSERT on the raw tables only; every table fed by a view
-- of a deduplicated table keeps the same dedup window, or a resent batch is
-- stored once but counted twice. TTLs here are the defaults; apply_retention
-- changes them from the settings. Statements end with ";" at the end of a line.
-- ${DATABASE} and ${ADMIN_USER} are filled in by migrate.py.

-- The OTel exponential-histogram bucket at scale 5; histogram.bucket_index() in Python.
CREATE FUNCTION IF NOT EXISTS agenttel_latency_bucket AS (d) ->
    if(d <= 0.001, toInt16(-32768), toInt16(ceil(log2(d) * 32) - 1));

CREATE TABLE IF NOT EXISTS ${DATABASE}.spans (
    tenant_id      LowCardinality(String),
    timestamp      DateTime64(6, 'UTC'),        -- span end: the SLI time
    start_time     DateTime64(6, 'UTC'),
    trace_id       String,
    span_id        String,
    parent_span_id String,
    service_name   LowCardinality(String),
    operation_name LowCardinality(String),
    span_kind      LowCardinality(String),
    status_code    UInt8,                       -- OTel: 0 unset, 1 ok, 2 error
    is_error       UInt8,
    status_message String,
    duration_ms    Float64,
    sample_weight  Float64 DEFAULT 1,           -- adjusted count from sampling
    attributes_string   Map(LowCardinality(String), String),
    attributes_number   Map(LowCardinality(String), Float64),
    attributes_bool     Map(LowCardinality(String), Bool),
    resource_attributes Map(LowCardinality(String), String),
    events         String,                      -- JSON
    INDEX idx_trace trace_id TYPE bloom_filter(0.001) GRANULARITY 1
) ENGINE = MergeTree
PARTITION BY toDate(timestamp)
ORDER BY (tenant_id, service_name, operation_name, timestamp)
TTL toDateTime(timestamp) + INTERVAL 7 DAY
SETTINGS ttl_only_drop_parts = 1, non_replicated_deduplication_window = 1000;

CREATE TABLE IF NOT EXISTS ${DATABASE}.sli_minute (
    tenant_id       LowCardinality(String),
    service_name    LowCardinality(String),
    operation_name  LowCardinality(String),
    bucket          DateTime('UTC'),
    total           SimpleAggregateFunction(sum, Float64),      -- sum of sampling weights
    errors          SimpleAggregateFunction(sum, Float64),
    latency_buckets SimpleAggregateFunction(sumMap, Map(Int16, Float64)),
    last_seen       SimpleAggregateFunction(max, DateTime64(6, 'UTC'))
) ENGINE = AggregatingMergeTree
PARTITION BY toDate(bucket)
ORDER BY (tenant_id, service_name, operation_name, bucket)
TTL bucket + INTERVAL 90 DAY
SETTINGS ttl_only_drop_parts = 1, non_replicated_deduplication_window = 1000, index_granularity = 1024;

CREATE MATERIALIZED VIEW IF NOT EXISTS ${DATABASE}.sli_minute_mv TO ${DATABASE}.sli_minute
DEFINER = ${ADMIN_USER} SQL SECURITY DEFINER AS
SELECT tenant_id, service_name, operation_name, toStartOfMinute(timestamp) AS bucket,
       sum(sample_weight) AS total,
       sumIf(sample_weight, is_error = 1) AS errors,
       sumMap(map(agenttel_latency_bucket(duration_ms), sample_weight)) AS latency_buckets,
       max(timestamp) AS last_seen
FROM ${DATABASE}.spans
GROUP BY tenant_id, service_name, operation_name, bucket;

CREATE TABLE IF NOT EXISTS ${DATABASE}.sli_hour (
    tenant_id       LowCardinality(String),
    service_name    LowCardinality(String),
    operation_name  LowCardinality(String),
    bucket          DateTime('UTC'),
    total           SimpleAggregateFunction(sum, Float64),
    errors          SimpleAggregateFunction(sum, Float64),
    latency_buckets SimpleAggregateFunction(sumMap, Map(Int16, Float64)),
    last_seen       SimpleAggregateFunction(max, DateTime64(6, 'UTC'))
) ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(bucket)
ORDER BY (tenant_id, service_name, operation_name, bucket)
TTL bucket + INTERVAL 395 DAY
SETTINGS ttl_only_drop_parts = 1, non_replicated_deduplication_window = 1000, index_granularity = 1024;

CREATE MATERIALIZED VIEW IF NOT EXISTS ${DATABASE}.sli_hour_mv TO ${DATABASE}.sli_hour
DEFINER = ${ADMIN_USER} SQL SECURITY DEFINER AS
SELECT tenant_id, service_name, operation_name, toStartOfHour(timestamp) AS bucket,
       sum(sample_weight) AS total,
       sumIf(sample_weight, is_error = 1) AS errors,
       sumMap(map(agenttel_latency_bucket(duration_ms), sample_weight)) AS latency_buckets,
       max(timestamp) AS last_seen
FROM ${DATABASE}.spans
GROUP BY tenant_id, service_name, operation_name, bucket;

-- The newest value of each derive-prefix attribute per operation, for the worker's
-- derive pass. value_type: s string, n number, b bool, r resource attribute.
-- The prefixes match base.DERIVE_PREFIXES (a test checks); changing them is a new migration.
CREATE TABLE IF NOT EXISTS ${DATABASE}.op_latest (
    tenant_id      LowCardinality(String),
    service_name   LowCardinality(String),
    operation_name LowCardinality(String),
    key            LowCardinality(String),
    value_type     LowCardinality(String),
    latest         AggregateFunction(argMax, String, DateTime64(6, 'UTC')),
    last_seen      SimpleAggregateFunction(max, DateTime64(6, 'UTC'))
) ENGINE = AggregatingMergeTree
ORDER BY (tenant_id, service_name, operation_name, key, value_type)
TTL toDateTime(last_seen) + INTERVAL 7 DAY
SETTINGS non_replicated_deduplication_window = 1000, index_granularity = 1024;

CREATE MATERIALIZED VIEW IF NOT EXISTS ${DATABASE}.op_latest_mv TO ${DATABASE}.op_latest
DEFINER = ${ADMIN_USER} SQL SECURITY DEFINER AS
SELECT tenant_id, service_name, operation_name, kv.1 AS key, kv.2 AS value_type,
       argMaxState(kv.3, timestamp) AS latest, max(timestamp) AS last_seen
FROM ${DATABASE}.spans
ARRAY JOIN arrayConcat(
    arrayMap((k, v) -> (k, 's', v),
             mapKeys(mapFilter((k, v) -> match(k, '^agenttel\\.(baseline|capacity|slo|deployment|deploy|topology|dependency)\\.'), attributes_string)),
             mapValues(mapFilter((k, v) -> match(k, '^agenttel\\.(baseline|capacity|slo|deployment|deploy|topology|dependency)\\.'), attributes_string))),
    arrayMap((k, v) -> (k, 'n', toString(v)),
             mapKeys(mapFilter((k, v) -> match(k, '^agenttel\\.(baseline|capacity|slo|deployment|deploy|topology|dependency)\\.'), attributes_number)),
             mapValues(mapFilter((k, v) -> match(k, '^agenttel\\.(baseline|capacity|slo|deployment|deploy|topology|dependency)\\.'), attributes_number))),
    arrayMap((k, v) -> (k, 'b', toString(v)),
             mapKeys(mapFilter((k, v) -> match(k, '^agenttel\\.(baseline|capacity|slo|deployment|deploy|topology|dependency)\\.'), attributes_bool)),
             mapValues(mapFilter((k, v) -> match(k, '^agenttel\\.(baseline|capacity|slo|deployment|deploy|topology|dependency)\\.'), attributes_bool))),
    arrayMap((k, v) -> (k, 'r', v),
             mapKeys(mapFilter((k, v) -> k IN ('service.version', 'deployment.environment'), resource_attributes)),
             mapValues(mapFilter((k, v) -> k IN ('service.version', 'deployment.environment'), resource_attributes)))
) AS kv
GROUP BY tenant_id, service_name, operation_name, key, value_type;

CREATE TABLE IF NOT EXISTS ${DATABASE}.logs (
    tenant_id       LowCardinality(String),
    timestamp       DateTime64(6, 'UTC'),
    service_name    LowCardinality(String),
    severity_text   LowCardinality(String),
    severity_number UInt8,
    trace_id        String,
    span_id         String,
    event_type      LowCardinality(String),
    body            String,
    attributes_string   Map(LowCardinality(String), String),
    attributes_number   Map(LowCardinality(String), Float64),
    attributes_bool     Map(LowCardinality(String), Bool),
    resource_attributes Map(LowCardinality(String), String),
    INDEX idx_trace trace_id TYPE bloom_filter(0.001) GRANULARITY 1
) ENGINE = MergeTree
PARTITION BY toDate(timestamp)
ORDER BY (tenant_id, service_name, timestamp)
TTL toDateTime(timestamp) + INTERVAL 30 DAY
SETTINGS ttl_only_drop_parts = 1, non_replicated_deduplication_window = 1000;

CREATE TABLE IF NOT EXISTS ${DATABASE}.metric_points (
    tenant_id      LowCardinality(String),
    service_name   LowCardinality(String),
    operation_name LowCardinality(String),
    metric_name    LowCardinality(String),
    timestamp      DateTime64(6, 'UTC'),
    value          Float64
) ENGINE = MergeTree
PARTITION BY toDate(timestamp)
ORDER BY (tenant_id, service_name, metric_name, operation_name, timestamp)
TTL toDateTime(timestamp) + INTERVAL 7 DAY
SETTINGS ttl_only_drop_parts = 1;

CREATE TABLE IF NOT EXISTS ${DATABASE}.metric_points_hour (
    tenant_id      LowCardinality(String),
    service_name   LowCardinality(String),
    operation_name LowCardinality(String),
    metric_name    LowCardinality(String),
    bucket         DateTime('UTC'),
    count          SimpleAggregateFunction(sum, UInt64),
    sum            SimpleAggregateFunction(sum, Float64),
    min            SimpleAggregateFunction(min, Float64),
    max            SimpleAggregateFunction(max, Float64)
) ENGINE = AggregatingMergeTree
PARTITION BY toYYYYMM(bucket)
ORDER BY (tenant_id, service_name, metric_name, operation_name, bucket)
TTL bucket + INTERVAL 395 DAY
SETTINGS ttl_only_drop_parts = 1, index_granularity = 1024;

CREATE MATERIALIZED VIEW IF NOT EXISTS ${DATABASE}.metric_points_hour_mv TO ${DATABASE}.metric_points_hour
DEFINER = ${ADMIN_USER} SQL SECURITY DEFINER AS
SELECT tenant_id, service_name, operation_name, metric_name, toStartOfHour(timestamp) AS bucket,
       count() AS count, sum(value) AS sum, min(value) AS min, max(value) AS max
FROM ${DATABASE}.metric_points
GROUP BY tenant_id, service_name, operation_name, metric_name, bucket;
