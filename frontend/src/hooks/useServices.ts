import { useQuery, useQueries } from '@tanstack/react-query'
import { api } from '../api/client'
import type { ServiceDetail } from '../api/client'
import { useTimeRange } from '../contexts/TimeRangeContext'

// The summaries cover the app-wide range. Keys hold its params (now-1h), not instants,
// so a live range doesn't make a new cache entry every tick. The object can't collide
// with a service's name in ['services', name].

export function useServices(options?: { refetchInterval?: number }) {
  const { from, to } = useTimeRange()
  return useQuery({
    queryKey: ['services', { from, to }],
    queryFn: () => api.listServices({ from, to }),
    refetchInterval: options?.refetchInterval,
  })
}

export function useService(name: string, options?: { refetchInterval?: number }) {
  const { from, to } = useTimeRange()
  return useQuery({
    queryKey: ['services', name, { from, to }],
    queryFn: () => api.getService(name, { from, to }),
    enabled: !!name,
    refetchInterval: options?.refetchInterval,
  })
}

/**
 * Batch-fetch details for multiple services in parallel using useQueries.
 * Shares the same ['services', name, range] cache keys as useService,
 * so data is shared between ServiceCards and the DependencyGraph.
 */
export function useServiceDetails(
  names: string[],
  options?: { refetchInterval?: number }
): { data: ServiceDetail[]; isLoading: boolean; isError: boolean } {
  const { from, to } = useTimeRange()
  const results = useQueries({
    queries: names.map(name => ({
      queryKey: ['services', name, { from, to }],
      queryFn: () => api.getService(name, { from, to }),
      refetchInterval: options?.refetchInterval,
    })),
  })

  const isLoading = results.some(r => r.isLoading)
  const isError = results.some(r => r.isError)
  const data = results
    .filter(r => r.data != null)
    .map(r => r.data as ServiceDetail)

  return { data, isLoading, isError }
}

/** A service's status over the top bar's range: each slice the worst of its SLOs (#250). */
export function useServiceStatusHistory(name: string) {
  const { from, to } = useTimeRange()
  return useQuery({
    queryKey: ['services', name, 'status-history', { from, to }],
    queryFn: () => api.getServiceStatusHistory(name, { from, to }),
    enabled: !!name,
    refetchInterval: 60_000,
  })
}
