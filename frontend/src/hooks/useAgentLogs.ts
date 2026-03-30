import { useQuery } from '@tanstack/react-query'
import { api } from '../api/client'
import type { LogEntry } from '../api/client'

export function useAgentLogs(agentId: string | undefined, since?: string, paused?: boolean) {
  return useQuery<{ entries: LogEntry[]; has_more: boolean; total_buffered: number }>({
    queryKey: ['agent-logs', agentId, since],
    queryFn: () => api.fetchAgentLogs(agentId!, { since, limit: 100 }),
    staleTime: 0,
    refetchInterval: paused ? false : 3000,
    enabled: !!agentId,
  })
}
