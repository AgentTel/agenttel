import { useInfiniteQuery, useQuery } from '@tanstack/react-query'
import { api, type AuditListParams } from '../api/client'

export function useAudit(agentId?: string, options?: { refetchInterval?: number }) {
  return useQuery({
    queryKey: ['audit', agentId],
    queryFn: () => api.listAudit(agentId),
    refetchInterval: options?.refetchInterval ?? 30000,
  })
}

/** The audit log a page at a time, newest first: each page asks for the one after the last. */
export function useAuditLog(params: Omit<AuditListParams, 'cursor'>) {
  return useInfiniteQuery({
    queryKey: ['audit', 'log', params],
    queryFn: ({ pageParam }) => api.listAuditPage({ ...params, cursor: pageParam ?? undefined }),
    initialPageParam: null as string | null,
    getNextPageParam: last => last.meta.next_cursor,
    refetchInterval: 30_000,
  })
}
