import { useQuery } from '@tanstack/react-query'
import { api } from '../api/client'
import type { AgentInfo } from '../api/client'

export function useAgent(agentId: string | undefined) {
  return useQuery<AgentInfo>({
    queryKey: ['agent', agentId],
    queryFn: () => api.fetchAgent(agentId!),
    staleTime: 10_000,
    refetchInterval: 15_000,
    enabled: !!agentId,
  })
}
