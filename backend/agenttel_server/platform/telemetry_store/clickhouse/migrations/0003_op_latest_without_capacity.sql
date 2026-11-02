-- 0003: op_latest stops keeping agenttel.capacity.*, which the derive pass no longer reads
-- and neither the SDK registry nor OTel defines (#172). MODIFY QUERY swaps the view's query in
-- one step, so no span misses it, and reruns safely. Rows it already kept age out at the
-- table's 7-day TTL; reads filter by base.DERIVE_PREFIXES until then.
ALTER TABLE ${DATABASE}.op_latest_mv MODIFY QUERY
SELECT tenant_id, service_name, operation_name, kv.1 AS key, kv.2 AS value_type,
       argMaxState(kv.3, timestamp) AS latest, max(timestamp) AS last_seen
FROM ${DATABASE}.spans
ARRAY JOIN arrayConcat(
    arrayMap((k, v) -> (k, 's', v),
             mapKeys(mapFilter((k, v) -> match(k, '^agenttel\\.(baseline|slo|deployment|deploy|topology|dependency)\\.'), attributes_string)),
             mapValues(mapFilter((k, v) -> match(k, '^agenttel\\.(baseline|slo|deployment|deploy|topology|dependency)\\.'), attributes_string))),
    arrayMap((k, v) -> (k, 'n', toString(v)),
             mapKeys(mapFilter((k, v) -> match(k, '^agenttel\\.(baseline|slo|deployment|deploy|topology|dependency)\\.'), attributes_number)),
             mapValues(mapFilter((k, v) -> match(k, '^agenttel\\.(baseline|slo|deployment|deploy|topology|dependency)\\.'), attributes_number))),
    arrayMap((k, v) -> (k, 'b', toString(v)),
             mapKeys(mapFilter((k, v) -> match(k, '^agenttel\\.(baseline|slo|deployment|deploy|topology|dependency)\\.'), attributes_bool)),
             mapValues(mapFilter((k, v) -> match(k, '^agenttel\\.(baseline|slo|deployment|deploy|topology|dependency)\\.'), attributes_bool))),
    arrayMap((k, v) -> (k, 'r', v),
             mapKeys(mapFilter((k, v) -> k IN ('service.version', 'deployment.environment'), resource_attributes)),
             mapValues(mapFilter((k, v) -> k IN ('service.version', 'deployment.environment'), resource_attributes)))
) AS kv
GROUP BY tenant_id, service_name, operation_name, key, value_type;
