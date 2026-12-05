import { useQuery } from '@tanstack/react-query'
import { api, type TimeseriesMeta } from '../api/client'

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

/**
 * The step a chart draws its reads at, in ms: the one the store answered them at (their meta's step_seconds), not always
 * the one asked for. Past the minute horizon (a range starting over 7 days ago) the store answers from its hourly rollup
 * whatever the ask, and drawn at the asked step every hour between two points would read as a gap. Where a chart's reads
 * were answered at different steps, the coarsest, so no read's own spacing is ever drawn as a gap. The asked step
 * (`askedMs`, chartResolution's) while none has answered, or where none says (a server whose meta has no step_seconds).
 */
export function chartStep(askedMs: number, ...reads: ({ meta: TimeseriesMeta | null } | null | undefined)[]): number {
  const answered = reads.flatMap(r => {
    const s = r?.meta?.step_seconds
    return typeof s === 'number' && Number.isFinite(s) && s > 0 ? [s * 1000] : []
  })
  return answered.length ? Math.max(...answered) : askedMs
}

export function useHealthScores() {
  return useQuery({
    queryKey: ['health', 'scores'],
    queryFn: api.getHealthScores,
    refetchInterval: 30_000,
  })
}
