import { useQuery } from '@tanstack/react-query'
import { api } from '../api/client'
import type { AgentReasoningTraceInfo } from '../api/client'

export function useAgentReasoning(agentId: string, actionId: string, enabled: boolean = false) {
  return useQuery<AgentReasoningTraceInfo>({
    queryKey: ['agent-reasoning', agentId, actionId],
    queryFn: () => api.fetchAgentReasoning(agentId, actionId),
    staleTime: Infinity,
    // A 404 means the action has no recorded reasoning; asking again won't change that.
    retry: false,
    enabled,
  })
}
