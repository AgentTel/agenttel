-- 0006: k8s metric points: data points on a resource that names a k8s object (a pod, container, volume, node,
-- workload or namespace), of any metric when it has no service.name and of a k8s.* or container.* gauge or sum
-- when it has one, as the OTel Collector's k8s_cluster and kubeletstats receivers send them (the telemetry store's
-- k8s.py). One row a point. A series is (cluster, namespace, object_kind,
-- object_name, pod, metric_name, attributes); node, workload and the resource go with each point. The
-- attributes are the point's own as compact sorted-key JSON text ('{}' for none), so every store groups a
-- series by the same bytes. No TTL: the retention run drops its days (migrate.PARTITION_EXPIRY, raw_days).
-- The ingest user gets INSERT on it (migrate.RAW_TABLES). The dedup window is the other raw tables'.
--
-- service_name is the resource's service.name as the service's own metric points store it ('' for none): that
-- service's metric series and latest values read its k8s points beside its own, under operation ''. A bloom
-- filter index on it skips the granules of other services, as the sort key leads with the namespace. The view
-- adds those points to the hourly metric rollup, so a service's hourly chart counts them for the rollup's days
-- and no point is stored twice:
--
--   k8s_metric_points ─▶ k8s_service_metric_points_hour_mv ─▶ metric_points_hour   (service_name != '' only)
--
-- It runs as its definer, as 0001's metric_points_hour_mv does: the ingest user inserts only the raw tables. A
-- batch resent with its token and deduplicated here adds nothing to the rollup through it. Reruns safely.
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
    value               Float64,
    service_name        LowCardinality(String),
    INDEX idx_service service_name TYPE bloom_filter(0.01) GRANULARITY 1
) ENGINE = MergeTree
PARTITION BY toDate(timestamp)
ORDER BY (tenant_id, namespace, metric_name, object_kind, object_name, timestamp)
SETTINGS non_replicated_deduplication_window = 1000;

CREATE MATERIALIZED VIEW IF NOT EXISTS ${DATABASE}.k8s_service_metric_points_hour_mv TO ${DATABASE}.metric_points_hour
DEFINER = ${ADMIN_USER} SQL SECURITY DEFINER AS
SELECT tenant_id, service_name, '' AS operation_name, metric_name, toStartOfHour(timestamp) AS bucket,
       count() AS count, sum(value) AS sum, min(value) AS min, max(value) AS max
FROM ${DATABASE}.k8s_metric_points
WHERE service_name != ''
GROUP BY tenant_id, service_name, metric_name, bucket;
