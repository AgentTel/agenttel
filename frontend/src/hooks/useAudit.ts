import { useQuery } from '@tanstack/react-query'
import { api } from '../api/client'

export function useAudit(agentId?: string) {
  return useQuery({
    queryKey: ['audit', agentId],
    queryFn: () => api.listAudit(agentId),
  })
}
