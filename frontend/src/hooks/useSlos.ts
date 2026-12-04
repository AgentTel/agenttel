import { useQuery, useQueries } from '@tanstack/react-query'
import { api, ResponseError, type SloListParams, type SloListPaginated, type TimeRangeParams } from '../api/client'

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
    // A 404 stays one: a removed SLO's old link says so at once
    retry: (failures, error) => !(error instanceof ResponseError && error.status === 404) && failures < 3,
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

/** The status history over the top bar's range, in slices that follow it. */
export function useSloStatusHistoryInRange(sloId: string, range: TimeRangeParams) {
  return useQuery({
    queryKey: ['slo-status-history', sloId, range.from, range.to],
    queryFn: () => api.getSloStatusHistoryInRange(sloId, range),
    enabled: !!sloId,
    refetchInterval: 60_000,
  })
}

/**
 * Requests, errors, SLI, burn rate and p99 per bucket over the top bar's range. `frozen` while a chart's
 * drill-down panel is open: the bars hold still, so the picked bucket doesn't move or change under it.
 */
export function useSloSeries(sloId: string, range: TimeRangeParams, options: { frozen?: boolean } = {}) {
  const frozen = !!options.frozen
  return useQuery({
    queryKey: ['slo-series', sloId, range.from, range.to],
    queryFn: () => api.getSloSeries(sloId, range),
    enabled: !!sloId,
    refetchInterval: frozen ? false : 30_000,
    refetchOnWindowFocus: !frozen,
    refetchOnReconnect: !frozen,
  })
}

/** The budget as of each step of the SLO's own window: it ignores the top bar. */
export function useSloBudgetHistory(sloId: string, options?: { enabled?: boolean }) {
  return useQuery({
    queryKey: ['slo-budget-history', sloId],
    queryFn: () => api.getSloBudgetHistory(sloId),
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
