    OtlpResourceMetrics,
def _count_data_points(rm: OtlpResourceMetrics) -> int:
    """Count gauge/sum/histogram data points across a ResourceMetrics block."""
    total = 0
    for sm in rm.scope_metrics:
        for metric in sm.metrics:
            if metric.gauge:
                total += len(metric.gauge.data_points)
            if metric.sum:
                total += len(metric.sum.data_points)
            if metric.histogram:
                total += len(metric.histogram.data_points)
    return total


    dropped = 0
            dropped += _count_data_points(rm)
    await ingest_stats.record_metrics(count=processed, tenant_id=_key.tenant_id)
    if dropped > 0:
        logger.warning(
            "OTLP /v1/metrics: dropped %d data points (no service.name; infra metrics not supported)",
            dropped,
        )
