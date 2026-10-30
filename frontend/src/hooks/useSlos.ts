import { useQuery, useQueries } from '@tanstack/react-query'
import { api, type SloListParams, type SloListPaginated } from '../api/client'

export function useSlos(options?: { refetchInterval?: number }) {
  return useQuery({ queryKey: ['slos'], queryFn: api.listSlos, ...options })
}

/**
 * Paginated SLO list with budgets joined server-side. Used by the SLOs page
 * and the SLO Agent active-SLOs tab — both consume the same endpoint so the
 * two views can't diverge.
 *
 * Default sort on the server is burn_rate DESC NULLS LAST so degraded SLOs
 * land on page 1 regardless of how many SLOs exist in total.
 */
export function useSlosPaginated(
  params: SloListParams,
  options?: { refetchInterval?: number; enabled?: boolean },
) {
  return useQuery<SloListPaginated>({
    queryKey: ['slos-paginated', params],
    queryFn: () => api.listSlosPaginated(params),
    ...options,
  })
}

export function useSloBudget(sloId: string) {
  return useQuery({
    queryKey: ['slo-budget', sloId],
    queryFn: () => api.getSlobudget(sloId),
    enabled: !!sloId,
    refetchInterval: 30000,
  })
}

/** The SLO's status history over the last 7, 28, 30 or 90 days, in hourly slices. */
export function useSloStatusHistory(sloId: string, period: string, options?: { enabled?: boolean }) {
  return useQuery({
    queryKey: ['slo-status-history', sloId, period],
    queryFn: () => api.getSloStatusHistory(sloId, period),
    enabled: !!sloId && (options?.enabled ?? true),
    refetchInterval: 60_000,
  })
}

export function useSloProposals(options?: { refetchInterval?: number }) {
  return useQuery({ queryKey: ['proposals'], queryFn: api.listProposals, ...options })
}

export function useSloBudgets(sloIds: string[]) {
  return useQueries({
    queries: sloIds.map(id => ({
      queryKey: ['slo-budget', id],
      queryFn: () => api.getSlobudget(id),
      refetchInterval: 60_000,
      enabled: sloIds.length > 0,
    })),
  })
}
