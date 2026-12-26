import { useEffect } from 'react'
import { hashKey, useInfiniteQuery, useQuery, useQueryClient, type InfiniteData, type Query } from '@tanstack/react-query'
import { api, type AuditListParams, type AuditPage } from '../api/client'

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

/** The pages a query has loaded: 0 for one that isn't paged (an array, a summary). */
function pagesLoaded(query: Pick<Query, 'state'>): number {
  return (query.state.data as { pages?: unknown[] } | undefined)?.pages?.length ?? 0
}

/**
 * An audit list someone has read past its first page, or is reading the next page of now: an
 * agent's new row leaves it as it is (useWebSocket). A refresh re-reads every loaded page, so
 * the top would move under someone reading further back, and one that lands while a page
 * loads cancels that page.
 */
export function readingFurtherBack(query: Pick<Query, 'state'>): boolean {
  return pagesLoaded(query) > 1 || (query.state.fetchStatus === 'fetching' && query.state.fetchMeta?.fetchMore != null)
}

/**
 * The audit log a page at a time, newest first: each page asks for the one after the last.
 * Its timer (every 30 s unless `refetchInterval` says otherwise), the window coming back into
 * focus and an agent's new row refresh it only while one page is loaded: a refetch re-reads
 * every loaded page, and someone reading further back doesn't need the top to move. Left, or
 * swapped for other params, it comes back at its first page, refreshing again.
 */
export function useAuditLog(params: Omit<AuditListParams, 'cursor'>, options?: { refetchInterval?: number }) {
  const qc = useQueryClient()
  const queryKey = ['audit', 'log', params]
  const every = options?.refetchInterval ?? 30_000
  const log = useInfiniteQuery({
    queryKey,
    queryFn: ({ pageParam }) => api.listAuditPage({ ...params, cursor: pageParam ?? undefined }),
    initialPageParam: null as string | null,
    getNextPageParam: last => last.meta.next_cursor,
    refetchInterval: query => (pagesLoaded(query) <= 1 ? every : false),
    refetchOnWindowFocus: query => pagesLoaded(query) <= 1,
  })

  const hash = hashKey(queryKey)
  useEffect(
    () => () => {
      const cached = qc.getQueryCache().get(hash)
      if (!cached || !readingFurtherBack(cached)) return
      const { queryKey: key } = cached
      // A fetch still running is dropped first, put back as it was: a next page would land on
      // every page it started from
      void qc.cancelQueries({ queryKey: key, exact: true })
      const state = qc.getQueryState<InfiniteData<AuditPage, string | null>>(key)
      const data = state?.data
      if (!data || data.pages.length <= 1) return
      // Read when it was, so the first page refreshes on the way back if it's stale
      qc.setQueryData<InfiniteData<AuditPage, string | null>>(
        key,
        { pages: data.pages.slice(0, 1), pageParams: data.pageParams.slice(0, 1) },
        { updatedAt: state.dataUpdatedAt },
      )
    },
    [qc, hash],
  )
  return log
}

/**
 * How many operations the SLO agent is waiting to propose an availability SLO for, until their requests can settle a
 * target they'd keep: those still waiting at the end of the last 7 days, the summary's availability wait groups
 * (GET /api/audit/summary). An operation waits a day at most, and says so again a week on. Undefined until it loads,
 * or if it can't.
 */
export function useAvailabilityWaits(): number | undefined {
  const query = useQuery({
    queryKey: ['audit', 'summary', 'availability-waits'],
    queryFn: () => api.getAuditSummary({ from: 'now-7d' }),
    refetchInterval: 60_000,
  })
  return query.data?.data
    .filter(g => g.availability_wait)
    .reduce((n, g) => n + (g.subjects_total || g.count + (g.outcomes.skipped ?? 0)), 0)
}
