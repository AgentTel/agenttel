import { useQuery } from '@tanstack/react-query'
import { api } from '../api/client'

/**
 * A series over the top bar's range: its points, and the plan they were read with (`meta`, its as_of the now the
 * server read them as of, the chart's now). The key holds the range's params (now-30d), so a live range keeps one cache
 * entry; each fetch asks for the instants as they are then.
 */
export function useRangeTimeseries(
  service: string,
  operation: string,
  metric: string,
  range: { from: string; to: string; start: Date; end: Date },
  resolution: string,
  options?: { enabled?: boolean },
) {
  return useQuery({
    queryKey: ['metrics', 'range', service, operation, metric, range.from, range.to, resolution],
    queryFn: () =>
      api.getChartTimeseries(service, operation, metric, range.start.toISOString(), range.end.toISOString(), resolution),
    enabled: !!service && !!metric && (options?.enabled ?? true),
    refetchInterval: 30_000,
  })
}

/** The chart step for a range, as the SLO page draws it: about 60 to 360 buckets. */
export function chartResolution(rangeMs: number): { resolution: string; bucketMs: number } {
  const MIN = 60_000
  const HOUR = 60 * MIN
  if (rangeMs <= HOUR) return { resolution: '1m', bucketMs: MIN }
  if (rangeMs <= 6 * HOUR) return { resolution: '5m', bucketMs: 5 * MIN }
  if (rangeMs <= 24 * HOUR) return { resolution: '15m', bucketMs: 15 * MIN }
  if (rangeMs <= 7 * 24 * HOUR) return { resolution: '1h', bucketMs: HOUR }
  if (rangeMs <= 30 * 24 * HOUR) return { resolution: '6h', bucketMs: 6 * HOUR }
  return { resolution: '1d', bucketMs: 24 * HOUR }
}

export function useHealthScores() {
  return useQuery({
    queryKey: ['health', 'scores'],
    queryFn: api.getHealthScores,
    refetchInterval: 30_000,
  })
}
