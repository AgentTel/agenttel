-- 0008: which k8s namespace and workload each service's spans come from, read from their resource
-- attributes as the OTel Collector's k8sattributes processor adds them.
--
--   spans ─▶ service_workloads_mv ─▶ service_workloads   one row a (service, cluster, namespace, workload)
--
-- The workload is the owner, the first of these keys with a value: k8s.deployment.name,
-- k8s.statefulset.name, k8s.daemonset.name, k8s.cronjob.name, k8s.job.name, k8s.replicaset.name. That is
-- the telemetry store's k8s.K8S_WORKLOAD_KEYS and k8s.span_workload in SQL (a test checks the two agree). An
-- empty value counts as absent; a span naming no namespace and no workload adds no row. Not partitioned and
-- one row a key, as op_latest: it keeps a TTL, which the retention run sets from raw_days (store._TTLS); the
-- one here is the default until it runs. The dedup window is spans', as 0001's rule says. Spans stored
-- before this file aren't read back into it: it fills as spans arrive. Reruns safely.
CREATE TABLE IF NOT EXISTS ${DATABASE}.service_workloads (
    tenant_id      LowCardinality(String),
    service_name   LowCardinality(String),
    cluster        LowCardinality(String),
    namespace      LowCardinality(String),
    workload_kind  LowCardinality(String),
    workload_name  LowCardinality(String),
    last_seen      SimpleAggregateFunction(max, DateTime64(6, 'UTC'))
) ENGINE = AggregatingMergeTree
ORDER BY (tenant_id, service_name, cluster, namespace, workload_kind, workload_name)
TTL toDateTime(last_seen) + INTERVAL 30 DAY
SETTINGS non_replicated_deduplication_window = 1000, index_granularity = 1024;

CREATE MATERIALIZED VIEW IF NOT EXISTS ${DATABASE}.service_workloads_mv TO ${DATABASE}.service_workloads
DEFINER = ${ADMIN_USER} SQL SECURITY DEFINER AS
SELECT tenant_id, service_name,
       resource_attributes['k8s.cluster.name'] AS cluster,
       resource_attributes['k8s.namespace.name'] AS namespace,
       multiIf(resource_attributes['k8s.deployment.name'] != '', 'deployment',
               resource_attributes['k8s.statefulset.name'] != '', 'statefulset',
               resource_attributes['k8s.daemonset.name'] != '', 'daemonset',
               resource_attributes['k8s.cronjob.name'] != '', 'cronjob',
               resource_attributes['k8s.job.name'] != '', 'job',
               resource_attributes['k8s.replicaset.name'] != '', 'replicaset', '') AS workload_kind,
       multiIf(resource_attributes['k8s.deployment.name'] != '', resource_attributes['k8s.deployment.name'],
               resource_attributes['k8s.statefulset.name'] != '', resource_attributes['k8s.statefulset.name'],
               resource_attributes['k8s.daemonset.name'] != '', resource_attributes['k8s.daemonset.name'],
               resource_attributes['k8s.cronjob.name'] != '', resource_attributes['k8s.cronjob.name'],
               resource_attributes['k8s.job.name'] != '', resource_attributes['k8s.job.name'],
               resource_attributes['k8s.replicaset.name'] != '', resource_attributes['k8s.replicaset.name'],
               '') AS workload_name,
       max(timestamp) AS last_seen
FROM ${DATABASE}.spans
WHERE resource_attributes['k8s.namespace.name'] != '' OR workload_kind != ''
GROUP BY tenant_id, service_name, cluster, namespace, workload_kind, workload_name;
