import { useQuery, useQueries } from '@tanstack/react-query'
import { api } from '../api/client'
import type { ServiceDetail } from '../api/client'

export function useServices(options?: { refetchInterval?: number }) {
  return useQuery({
    queryKey: ['services'],
    queryFn: api.listServices,
    refetchInterval: options?.refetchInterval,
  })
}

export function useService(name: string, options?: { refetchInterval?: number }) {
  return useQuery({
    queryKey: ['services', name],
    queryFn: () => api.getService(name),
    enabled: !!name,
    refetchInterval: options?.refetchInterval,
  })
}

/**
 * Batch-fetch details for multiple services in parallel using useQueries.
 * Shares the same ['services', name] cache keys as useService,
 * so data is shared between ServiceCards and the DependencyGraph.
 */
export function useServiceDetails(
  names: string[],
  options?: { refetchInterval?: number }
): { data: ServiceDetail[]; isLoading: boolean; isError: boolean } {
  const results = useQueries({
    queries: names.map(name => ({
      queryKey: ['services', name],
      queryFn: () => api.getService(name),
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
