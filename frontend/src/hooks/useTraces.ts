import { useQuery } from '@tanstack/react-query'
import { api, isRefusal } from '../api/client'
import { DAY } from '../lib/time-range'
import type { TraceSummary, TraceDetail, SpanInfo } from '../api/client'

/** What the Traces page's tabs share. Keys hold the range's params (now-1h), not instants. */
interface TraceFilters {
  service_name?: string
  from: string
  to: string
}

/** The slow and errors tabs list spans, which they can also narrow to one operation and to entry spans. */
interface SpanFilters extends TraceFilters {
  operation?: string
  entry?: 'served'
}

/**
 * How often the open tab's list reads again. Long ranges cost the store far more and
 * change little in 15 s; a paused range doesn't change at all.
 */
export function tracePollMs(rangeMs: number, live: boolean): number | false {
  if (!live) return false
  return rangeMs >= DAY ? 60_000 : 15_000
}

/** How a tab's list reads: `active` when it's the open tab, polling every `pollMs`. */
interface TabReads {
  active: boolean
  pollMs: number | false
}

/**
 * A closed tab's list reads once, for its badge, and not again until it's opened. Opening
 * it reads again if what it holds is stale. A refusal (a range too long, a query too
 * expensive) isn't retried. With nothing to show it isn't polled either, until someone
 * presses Retry; a list that has answered before keeps polling, as it was near the limit.
 */
function tabOptions({ active, pollMs }: TabReads) {
  return {
    enabled: (query: { state: { data: unknown } }) => active || query.state.data === undefined,
    refetchInterval: (query: { state: { data: unknown; error: unknown } }) =>
      active && (query.state.data !== undefined || !isRefusal(query.state.error)) ? pollMs : false,
    retry: (failures: number, error: unknown) => failures < 3 && !isRefusal(error),
  } as const
}

export function useTraces(params: TraceFilters & { limit?: number }, reads: TabReads) {
  return useQuery({
    queryKey: ['traces', 'list', params],
    queryFn: () => api.listTraces(params),
    ...tabOptions(reads),
  })
}

export function useTrace(traceId: string) {
  return useQuery({
    queryKey: ['traces', traceId],
    queryFn: () => api.getTrace(traceId),
    enabled: !!traceId,
    refetchInterval: 10_000,
  })
}

export function useSlowTraces(minDurationMs: number, filters: SpanFilters, reads: TabReads) {
  return useQuery({
    queryKey: ['traces', 'slow', minDurationMs, filters],
    queryFn: () => api.listSlowTraces(minDurationMs, filters),
    ...tabOptions(reads),
  })
}

export function useErrorTraces(filters: SpanFilters, reads: TabReads) {
  return useQuery({
    queryKey: ['traces', 'errors', filters],
    queryFn: () => api.listErrorTraces(filters),
    ...tabOptions(reads),
  })
}

export type { TraceSummary, TraceDetail, SpanInfo }
