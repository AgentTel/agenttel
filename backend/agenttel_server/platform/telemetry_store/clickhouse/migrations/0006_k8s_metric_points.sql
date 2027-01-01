-- 0006: k8s metric points: data points on a resource that names a k8s object (a pod, container, volume, node,
-- workload or namespace), of any metric when it has no service.name and of a k8s.* or container.* metric when it
-- has one, as the OTel Collector's k8s_cluster and kubeletstats receivers send them (the telemetry store's
-- k8s.py). One row a point. A series is (cluster, namespace, object_kind,
-- object_name, pod, metric_name, attributes); node, workload and the resource go with each point. The
-- attributes are the point's own as compact sorted-key JSON text ('{}' for none), so every store groups a
-- series by the same bytes. No TTL: the retention run drops its days (migrate.PARTITION_EXPIRY, raw_days).
-- The ingest user gets INSERT on it (migrate.RAW_TABLES). The dedup window is the other raw tables'. Reruns
-- safely.
CREATE TABLE IF NOT EXISTS ${DATABASE}.k8s_metric_points (
    tenant_id           LowCardinality(String),
    timestamp           DateTime64(6, 'UTC'),
    cluster             LowCardinality(String),
    namespace           LowCardinality(String),
    object_kind         LowCardinality(String),
    object_name         String,
    pod                 String,
    node                LowCardinality(String),
    workload_kind       LowCardinality(String),
    workload_name       LowCardinality(String),
    metric_name         LowCardinality(String),
    attributes          String,
    resource_attributes Map(LowCardinality(String), String),
    value               Float64
) ENGINE = MergeTree
PARTITION BY toDate(timestamp)
ORDER BY (tenant_id, namespace, metric_name, object_kind, object_name, timestamp)
SETTINGS non_replicated_deduplication_window = 1000;
