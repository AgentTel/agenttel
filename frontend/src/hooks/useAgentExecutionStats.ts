import { useQuery } from '@tanstack/react-query'
import { api } from '../api/client'
import type { AgentExecutionStatsInfo } from '../api/client'

/**
 * Fetch an agent's execution-success / liveness stats — "did act() return
 * without raising?". This is NOT decision quality; a sudden drop means the
 * agent code is broken. Renamed from useAgentAccuracy in #66.
 */
export function useAgentExecutionStats(agentId: string | undefined) {
  return useQuery<AgentExecutionStatsInfo>({
    queryKey: ['agent-execution-stats', agentId],
    queryFn: () => api.fetchAgentExecutionStats(agentId!),
    staleTime: 30_000,
    enabled: !!agentId,
  })
}
