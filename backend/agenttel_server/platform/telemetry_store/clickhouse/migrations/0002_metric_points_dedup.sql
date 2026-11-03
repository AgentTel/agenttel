-- 0002: the dedup window on the metric point tables, as 0001 gives the span and log
-- tables, so an OTLP metrics batch resent with its dedup token is stored
-- once in metric_points and counted once in metric_points_hour.
ALTER TABLE ${DATABASE}.metric_points MODIFY SETTING non_replicated_deduplication_window = 1000;
ALTER TABLE ${DATABASE}.metric_points_hour MODIFY SETTING non_replicated_deduplication_window = 1000;
