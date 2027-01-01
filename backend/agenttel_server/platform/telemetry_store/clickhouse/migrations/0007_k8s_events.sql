-- 0007: k8s events: one row an observation of a k8s Event, written by log ingest beside the log record it
-- came from, as the OTel Collector's k8sobjects and k8s_events receivers send them (the telemetry store's
-- k8s.py). An event is (cluster, uid); k8s updates an Event in place, so one event is seen again as its count
-- grows, and reads take each event's newest observation. No TTL: the retention run drops its days with the
-- logs' (migrate.PARTITION_EXPIRY, log_days). The ingest user gets INSERT on it (migrate.RAW_TABLES). The
-- dedup window is the other raw tables'. Reruns safely.
CREATE TABLE IF NOT EXISTS ${DATABASE}.k8s_events (
    tenant_id    LowCardinality(String),
    timestamp    DateTime64(6, 'UTC'),
    cluster      LowCardinality(String),
    namespace    LowCardinality(String),
    uid          String,
    object_kind  LowCardinality(String),
    object_name  String,
    reason       LowCardinality(String),
    type         LowCardinality(String),
    count        UInt32
) ENGINE = MergeTree
PARTITION BY toDate(timestamp)
ORDER BY (tenant_id, namespace, timestamp)
SETTINGS non_replicated_deduplication_window = 1000;
