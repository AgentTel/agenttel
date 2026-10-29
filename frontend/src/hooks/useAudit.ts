import { useQuery } from '@tanstack/react-query'
import { api } from '../api/client'

export function useAudit(agentId?: string, options?: { refetchInterval?: number }) {
  return useQuery({
    queryKey: ['audit', agentId],
    queryFn: () => api.listAudit(agentId),
    refetchInterval: options?.refetchInterval ?? 30000,
  })
}

/** An agent's newest action worth reading (routine reports left out), for its card on Home. */
export function useLatestAgentAction(agentId: string) {
  const query = useQuery({
    queryKey: ['audit', 'latest', agentId],
    queryFn: () => api.listAuditPage({ agent: agentId, limit: 1 }),
    refetchInterval: 60_000,
  })
  return query.data?.data[0] ?? null
}

/** The changelog: the newest actions worth reading, by agents and people. */
export function useRecentActions(limit = 20) {
  return useQuery({
    queryKey: ['audit', 'recent', limit],
    queryFn: () => api.listAuditPage({ limit }),
    refetchInterval: 60_000,
  })
}
