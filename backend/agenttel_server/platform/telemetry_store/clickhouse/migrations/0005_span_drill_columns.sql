-- 0005: spans keep, as columns, what the drill-down reads filter and group raw spans on, so those
-- reads scan a byte or two per span instead of its kind, parent and attribute maps:
--
--   entry_class      the class the rollups count the span under (0004): 1 deciding, 2 other, 3 an INTERNAL root
--   latency_bucket   the histogram bucket the rollups count it in (agenttel_latency_bucket, 0001)
--   http_status      http.response.status_code, else http.status_code; 0 for none
--   grpc_status      rpc.grpc.status_code; -1 for none, since 0 is OK
--   service_version  the service.version resource attribute; '' for none
--
-- The class and the bucket are the rollups' own rules written out, so a raw span is slow or an entry
-- span by the very rule that counted it in its rollup row. The class is 0004's views' expression. The
-- bucket is the function's, with one change: the conversion to Int16 is outside the if, because an
-- insert works out both branches for every row, and converting log2(0) = -inf fails the whole insert.
-- The function isn't called: it can be replaced or dropped apart from this table. Tests check both
-- against the views, the function, and models.service and histogram in Python. A status is the first
-- of its keys that holds a whole number in the column's range, as a number or as text ("503",
-- "503.0"): a bool, any other text or a fraction there is no status, and the next key is read.
--
-- MATERIALIZED columns are never inserted (queries.SPAN_COLUMNS names the others), and SELECT * leaves
-- them out. Adding them changes metadata only: nothing is rewritten. Parts written before this file
-- compute them when read, and get them written at their next merge; the spans TTL drops those parts
-- whole (ttl_only_drop_parts). Reruns safely.
ALTER TABLE ${DATABASE}.spans
    ADD COLUMN IF NOT EXISTS entry_class UInt8 MATERIALIZED
        toUInt8(multiIf(span_kind NOT IN ('CLIENT', 'INTERNAL', 'PRODUCER'), 1, span_kind = 'INTERNAL' AND parent_span_id = '', 3, 2)),
    ADD COLUMN IF NOT EXISTS latency_bucket Int16 MATERIALIZED
        toInt16(if(duration_ms <= 0.001, -32768, ceil(log2(duration_ms) * 32) - 1)),
    ADD COLUMN IF NOT EXISTS http_status UInt16 MATERIALIZED
        ifNull(toUInt16(arrayFirstOrNull(code -> code = floor(code) AND code BETWEEN 1 AND 65535, arrayMap(
            k -> if(mapContains(attributes_number, k), attributes_number[k],
                    if(match(attributes_string[k], '^[0-9]+(\\.0+)?$'), toFloat64OrZero(attributes_string[k]), nan)),
            ['http.response.status_code', 'http.status_code']))), 0),
    ADD COLUMN IF NOT EXISTS grpc_status Int16 MATERIALIZED
        ifNull(toInt16(arrayFirstOrNull(code -> code = floor(code) AND code BETWEEN 0 AND 32767, arrayMap(
            k -> if(mapContains(attributes_number, k), attributes_number[k],
                    if(match(attributes_string[k], '^[0-9]+(\\.0+)?$'), toFloat64OrZero(attributes_string[k]), nan)),
            ['rpc.grpc.status_code']))), -1),
    ADD COLUMN IF NOT EXISTS service_version LowCardinality(String) MATERIALIZED resource_attributes['service.version'];
