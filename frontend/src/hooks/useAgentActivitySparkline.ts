import { useQuery } from '@tanstack/react-query'
import { useMemo } from 'react'
import { api } from '../api/client'

/**
 * Returns 12 data points (5-min buckets, last 1h) representing agent action counts.
 * Used by SidebarSparkline component.
 */
export function useAgentActivitySparkline(agentId: string) {
  const query = useQuery({
    queryKey: ['agent-activity', agentId],
    queryFn: () => api.listAudit(agentId),
    enabled: !!agentId,
    refetchInterval: 60_000,
  })

  const data = useMemo(() => {
    if (!query.data) return Array(12).fill(0) as number[]

    const now = Date.now()
    const oneHourAgo = now - 60 * 60 * 1000
    const bucketSize = 5 * 60 * 1000 // 5 min
    const buckets = Array(12).fill(0) as number[]

    for (const entry of query.data) {
      const ts = new Date(entry.timestamp).getTime()
      if (ts < oneHourAgo || ts > now) continue
      const bucketIndex = Math.floor((ts - oneHourAgo) / bucketSize)
      if (bucketIndex >= 0 && bucketIndex < 12) {
        buckets[bucketIndex] = (buckets[bucketIndex] || 0) + 1
      }
    }

    return buckets
  }, [query.data])

  return { data, isLoading: query.isLoading }
}
