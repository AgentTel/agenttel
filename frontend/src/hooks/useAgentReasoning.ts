import { useQuery } from '@tanstack/react-query'
import { api } from '../api/client'
import type { AgentReasoningTraceInfo } from '../api/client'

export function useAgentReasoning(agentId: string, actionId: string, enabled: boolean = false) {
  return useQuery<AgentReasoningTraceInfo>({
    queryKey: ['agent-reasoning', agentId, actionId],
    queryFn: () => api.fetchAgentReasoning(agentId, actionId),
    staleTime: Infinity,
    enabled,
  })
}
