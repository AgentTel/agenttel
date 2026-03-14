import { useQuery } from '@tanstack/react-query'
import { api } from '../api/client'

export function useAudit(agentId?: string, options?: { refetchInterval?: number }) {
  return useQuery({
    queryKey: ['audit', agentId],
    queryFn: () => api.listAudit(agentId),
    refetchInterval: options?.refetchInterval ?? 30000,
  })
}
