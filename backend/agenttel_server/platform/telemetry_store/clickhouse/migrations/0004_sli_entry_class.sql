-- 0004: the SLI rollups say which spans an operation served, so an SLI can count what a service
-- serves (#353). A key (an operation, or a service read whole) with a deciding span counts its entry
-- spans; a key with none counts all its spans.
--
--   spans ──┬─▶ sli_minute, sli_hour   per entry_class too: 0 from before this file, 1 deciding,
--           │                          2 other, 3 an INTERNAL root
--           └─▶ sli_entry_ops          one row per operation: when it last had a deciding span
--
-- As models.service has it (a test checks). A deciding span (is_deciding_span) is a SERVER, CONSUMER
-- or unknown kind, with a parent or without; only these decide that a key has entry spans. An INTERNAL
-- root (class 3), as a scheduled job's run, counts where a key has deciding spans, but never decides:
-- a missing parent is also what lost trace context or a background thread leaves, so one stray span
-- mustn't change what an operation or a service counts. Class 2 is a CLIENT or PRODUCER span, with a
-- parent or without, and an INTERNAL child. The class holds the parent check, which a raw kind in the
-- key couldn't: an INTERNAL root and an INTERNAL child are different classes.
--
-- Nothing is rewritten or deleted, and nothing is backfilled. A new column at the end of a sorting
-- key is a metadata change (it can't have a default expression; a UInt8 reads as 0 without one).
-- Rows already stored read as class 0: their spans' kinds were never kept. They count as an unknown
-- kind does, so they read as they did, and they say nothing about whether a key has entry spans,
-- because they may all be calls out. That's why sli_entry_ops starts empty.
--
-- In this order, so the views never write a column that isn't there. A span written before the views
-- change lands in class 0 in both rollups, read like the rows before it. One written between the last
-- two statements, which change the minute view and then the hourly one, gets its entry class in
-- sli_minute and class 0 in sli_hour: reads from minutes, as burn rows are, and reads from hours, as a
-- 30-day budget is, can count those spans by different rules. Every statement reruns safely. A backend
-- rolled back to before this file reads the same totals: it sums the classes.
ALTER TABLE ${DATABASE}.sli_minute
    ADD COLUMN IF NOT EXISTS entry_class UInt8,
    MODIFY ORDER BY (tenant_id, service_name, operation_name, bucket, entry_class);

ALTER TABLE ${DATABASE}.sli_hour
    ADD COLUMN IF NOT EXISTS entry_class UInt8,
    MODIFY ORDER BY (tenant_id, service_name, operation_name, bucket, entry_class);

-- Read on every SLI read, so a 5-minute read doesn't scan a key's months of hourly rows. Its TTL
-- only tidies: reads filter by series.entry_cutoff, whose lookback is 90 days.
CREATE TABLE IF NOT EXISTS ${DATABASE}.sli_entry_ops (
    tenant_id      LowCardinality(String),
    service_name   LowCardinality(String),
    operation_name LowCardinality(String),
    last_entry     SimpleAggregateFunction(max, DateTime64(6, 'UTC'))
) ENGINE = AggregatingMergeTree
ORDER BY (tenant_id, service_name, operation_name)
TTL toDateTime(last_entry) + INTERVAL 91 DAY
SETTINGS non_replicated_deduplication_window = 1000, index_granularity = 1024;

CREATE MATERIALIZED VIEW IF NOT EXISTS ${DATABASE}.sli_entry_ops_mv TO ${DATABASE}.sli_entry_ops
DEFINER = ${ADMIN_USER} SQL SECURITY DEFINER AS
SELECT tenant_id, service_name, operation_name, max(timestamp) AS last_entry
FROM ${DATABASE}.spans
WHERE span_kind NOT IN ('CLIENT', 'INTERNAL', 'PRODUCER')
GROUP BY tenant_id, service_name, operation_name;

ALTER TABLE ${DATABASE}.sli_minute_mv MODIFY QUERY
SELECT tenant_id, service_name, operation_name, toStartOfMinute(timestamp) AS bucket,
       toUInt8(multiIf(span_kind NOT IN ('CLIENT', 'INTERNAL', 'PRODUCER'), 1, span_kind = 'INTERNAL' AND parent_span_id = '', 3, 2)) AS entry_class,
       sum(sample_weight) AS total,
       sumIf(sample_weight, is_error = 1) AS errors,
       sumMap(map(agenttel_latency_bucket(duration_ms), sample_weight)) AS latency_buckets,
       max(timestamp) AS last_seen
FROM ${DATABASE}.spans
GROUP BY tenant_id, service_name, operation_name, bucket, entry_class;

ALTER TABLE ${DATABASE}.sli_hour_mv MODIFY QUERY
SELECT tenant_id, service_name, operation_name, toStartOfHour(timestamp) AS bucket,
       toUInt8(multiIf(span_kind NOT IN ('CLIENT', 'INTERNAL', 'PRODUCER'), 1, span_kind = 'INTERNAL' AND parent_span_id = '', 3, 2)) AS entry_class,
       sum(sample_weight) AS total,
       sumIf(sample_weight, is_error = 1) AS errors,
       sumMap(map(agenttel_latency_bucket(duration_ms), sample_weight)) AS latency_buckets,
       max(timestamp) AS last_seen
FROM ${DATABASE}.spans
GROUP BY tenant_id, service_name, operation_name, bucket, entry_class;
