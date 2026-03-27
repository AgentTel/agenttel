import { useQuery } from '@tanstack/react-query'
import { api } from '../api/client'

export function useTopology() {
  return useQuery({
    queryKey: ['topology'],
    queryFn: () => api.getTopology(),
    refetchInterval: 30_000,
    staleTime: 10_000,
  })
}

export function useTopologyEdge(source: string, target: string, enabled: boolean) {
  return useQuery({
    queryKey: ['topology', 'edge', source, target],
    queryFn: () => api.getTopologyEdge(source, target),
    enabled,
    staleTime: 10_000,
  })
}
