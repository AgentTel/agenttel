import { useQuery } from '@tanstack/react-query'
import { api } from '../api/client'
import { useTimeRange } from '../contexts/TimeRangeContext'

/** The map's service summaries cover the app-wide range; the key holds its params. */
export function useTopology() {
  const { from, to } = useTimeRange()
  return useQuery({
    queryKey: ['topology', { from, to }],
    queryFn: () => api.getTopology({ from, to }),
    refetchInterval: 30_000,
    staleTime: 10_000,
  })
}

/** The edge endpoint has no range: its trends are always the last 24 hours. */
export function useTopologyEdge(source: string, target: string, enabled: boolean) {
  return useQuery({
    queryKey: ['topology', 'edge', source, target],
    queryFn: () => api.getTopologyEdge(source, target),
    enabled,
    staleTime: 10_000,
  })
}
