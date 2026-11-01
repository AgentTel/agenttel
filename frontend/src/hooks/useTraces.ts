import { useQuery } from '@tanstack/react-query'
import { api } from '../api/client'
import type { TraceSummary, TraceDetail, SpanInfo } from '../api/client'

/** What the Traces page's tabs share. Keys hold the range's params (now-1h), not instants. */
interface TraceFilters {
  service_name?: string
  from: string
  to: string
}

export function useTraces(params: TraceFilters & { limit?: number }) {
  return useQuery({
    queryKey: ['traces', 'list', params],
    queryFn: () => api.listTraces(params),
    refetchInterval: 15_000,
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

export function useSlowTraces(minDurationMs: number, filters: TraceFilters) {
  return useQuery({
    queryKey: ['traces', 'slow', minDurationMs, filters],
    queryFn: () => api.listSlowTraces(minDurationMs, filters),
    refetchInterval: 15_000,
  })
}

export function useErrorTraces(filters: TraceFilters) {
  return useQuery({
    queryKey: ['traces', 'errors', filters],
    queryFn: () => api.listErrorTraces(filters),
    refetchInterval: 15_000,
  })
}

export type { TraceSummary, TraceDetail, SpanInfo }
