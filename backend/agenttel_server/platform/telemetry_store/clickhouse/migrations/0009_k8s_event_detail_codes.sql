-- 0009: k8s events keep which of Kubernetes' fixed phrases each event's message held: the codes log ingest
-- finds in the message for a closed list of phrases (the telemetry store's k8s.py, K8S_EVENT_DETAIL_PHRASES),
-- sorted, each once. The column holds no text of the message. Adding it changes metadata only: nothing is
-- rewritten, and parts written before this file read [] (no codes). The ingest user's INSERT and the reader's
-- SELECT are per table, so no grant changes. Reruns safely.
ALTER TABLE ${DATABASE}.k8s_events ADD COLUMN IF NOT EXISTS detail_codes Array(LowCardinality(String)) DEFAULT [];
