import { useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { api, type AuditListParams } from '../api/client'

export function useAudit(agentId?: string, options?: { refetchInterval?: number }) {
  return useQuery({
    queryKey: ['audit', agentId],
    queryFn: () => api.listAudit(agentId),
    refetchInterval: options?.refetchInterval ?? 30000,
  })
}

/**
 * An agent's newest action worth reading (routine reports left out), for its card on Home: its own,
 * not a person's filed under it (an approval it asked for, a freeze set by hand).
 */
export function useLatestAgentAction(agentId: string) {
  const query = useQuery({
    queryKey: ['audit', 'latest', agentId],
    queryFn: () => api.listAuditPage({ agent: agentId, actor: 'agent', limit: 1 }),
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

/**
 * The audit log a page at a time, newest first: each page asks for the one after the last.
 * It refreshes only while one page is loaded: a refetch re-reads every loaded page, and
 * someone reading further back doesn't need the top to move.
 */
export function useAuditLog(params: Omit<AuditListParams, 'cursor'>) {
  return useInfiniteQuery({
    queryKey: ['audit', 'log', params],
    queryFn: ({ pageParam }) => api.listAuditPage({ ...params, cursor: pageParam ?? undefined }),
    initialPageParam: null as string | null,
    getNextPageParam: last => last.meta.next_cursor,
    refetchInterval: query => ((query.state.data?.pages.length ?? 0) <= 1 ? 30_000 : false),
  })
}
