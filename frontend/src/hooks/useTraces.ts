import { useQuery } from '@tanstack/react-query'
import { api } from '../api/client'
import type { TraceSummary, TraceDetail, SpanInfo } from '../api/client'

export function useTraces(params?: { service_name?: string; min_duration_ms?: number; limit?: number }) {
  return useQuery({
    queryKey: ['traces', params?.service_name, params?.limit],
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

export function useSlowTraces(minDurationMs?: number) {
  return useQuery({
    queryKey: ['traces', 'slow', minDurationMs],
    queryFn: () => api.listSlowTraces(minDurationMs),
    refetchInterval: 15_000,
  })
}

export function useErrorTraces() {
  return useQuery({
    queryKey: ['traces', 'errors'],
    queryFn: () => api.listErrorTraces(),
    refetchInterval: 15_000,
  })
}

export type { TraceSummary, TraceDetail, SpanInfo }
