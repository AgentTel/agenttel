/**
 * React Query hooks for SLO Agent V2 APIs (T14).
 */

import { useMutation, useQuery, useQueryClient, type QueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import { toastDone, toastFailed } from '@/ui/toast'
import { api, ResponseError } from '../api/client'
import type {
  CorrectionWindowCreateBody,
  CorrectionWindowInfo,
  SloInsightsResponseData,
  SloTargetUpdateBody,
  StatusHistoryResponse,
  TargetEditResponse,
} from '../api/client'

export function useSloStatusHistory(sloId: string | undefined, period = '30d') {
  return useQuery<StatusHistoryResponse>({
    queryKey: ['slo-status-history', sloId, period],
    queryFn: () => api.getSloStatusHistory(sloId!, period),
    enabled: !!sloId,
    staleTime: 30_000,
  })
}

export function useSloCorrectionWindows(sloId: string | undefined) {
  return useQuery<CorrectionWindowInfo[]>({
    queryKey: ['slo-correction-windows', sloId],
    queryFn: () => api.getSloCorrectionWindows(sloId!),
    enabled: !!sloId,
    staleTime: 60_000,
  })
}

/**
 * What adding or removing a correction changes: the SLO's budget, its history and burn rows, its
 * corrections, and every screen with a budget or a zone on it. The budget is measured before the
 * answer, but can be an older one on a slow store: its `stale_since` says so, and the page reads it.
 */
function refreshAfterCorrection(queryClient: QueryClient, sloId: string) {
  for (const queryKey of [
    ['slo-budget', sloId],
    ['slo-budget-history', sloId],
    ['slo-correction-windows', sloId],
    ['slo-status-history', sloId],
    ['slos'],
    ['slos-paginated'],
    ['services'],
    ['agent-insights'],
    ['audit'],
  ]) {
    void queryClient.invalidateQueries({ queryKey })
  }
}

/** Adds one. Its refusals (an overlap, the span, 90 days) are for the dialog to show, so no toast. */
export function useCreateCorrectionWindow(sloId: string) {
  const queryClient = useQueryClient()
  return useMutation<CorrectionWindowInfo, Error, CorrectionWindowCreateBody>({
    mutationFn: body => api.createCorrectionWindow(sloId, body),
    onSuccess: () => {
      toastDone('Correction added. Recorded in the audit log.')
      refreshAfterCorrection(queryClient, sloId)
    },
  })
}

/** Removes one. A 404 is one already gone, a second click's or someone else's: the page catches up. */
export function useRemoveCorrectionWindow(sloId: string) {
  const queryClient = useQueryClient()
  return useMutation<CorrectionWindowInfo | null, Error, string>({
    mutationFn: async windowId => {
      try {
        return await api.removeCorrectionWindow(sloId, windowId)
      } catch (err) {
        if (err instanceof ResponseError && err.status === 404) return null
        throw err
      }
    },
    onSuccess: removed => {
      toastDone(removed ? 'Correction removed. Recorded in the audit log.' : 'That correction was already removed.')
      refreshAfterCorrection(queryClient, sloId)
    },
    onError: (err: Error) => toastFailed("Couldn't remove the correction", err.message),
  })
}

export function useEditSloTarget() {
  const queryClient = useQueryClient()
  return useMutation<TargetEditResponse, Error, { sloId: string; body: SloTargetUpdateBody }>({
    mutationFn: ({ sloId, body }) => api.patchSloTarget(sloId, body),
    onSuccess: (data) => {
      toast.success(`Target changed to ${data.slo.statement}. Recorded in the audit log.`)
      // Every list and detail that shows the target or its budget.
      for (const key of ['slos', 'slos-paginated', 'agent-insights', 'slo-budget']) {
        queryClient.invalidateQueries({ queryKey: [key] })
      }
    },
    onError: (err: Error) => toast.error(`Failed to update target: ${err.message}`),
  })
}

export function useCreateCompositeSlo() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (body: { name: string; service_name: string; description?: string; child_slis: { slo_id: string; weight: number; label?: string }[]; window_days?: number }) =>
      api.createCompositeSlo(body),
    onSuccess: () => {
      toast.success('Composite SLO created')
      queryClient.invalidateQueries({ queryKey: ['slos'] })
    },
    onError: (err: Error) => toast.error(`Failed to create composite SLO: ${err.message}`),
  })
}

export function useSloInsights(category?: string, serviceName?: string) {
  return useQuery<SloInsightsResponseData>({
    queryKey: ['slo-insights', category, serviceName],
    queryFn: () => api.getSloInsights({ category, service_name: serviceName }),
    staleTime: 30_000,
  })
}

export function useAnalyzeService() {
  return useMutation({
    mutationFn: (serviceName: string) => api.analyzeService(serviceName),
    onSuccess: (data) => {
      toast.success(data.message)
    },
    onError: (err: Error) => toast.error(`Analysis failed: ${err.message}`),
  })
}
