/**
 * React Query hooks for SLO Agent V2 APIs (T14).
 */

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import { api } from '../api/client'
import { formatSloTarget } from '../lib/format'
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

export function useCreateCorrectionWindow(sloId: string) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (body: CorrectionWindowCreateBody) => api.createCorrectionWindow(sloId, body),
    onSuccess: () => {
      toast.success('Correction window created')
      queryClient.invalidateQueries({ queryKey: ['slo-correction-windows', sloId] })
      queryClient.invalidateQueries({ queryKey: ['slo-status-history', sloId] })
    },
    onError: (err: Error) => toast.error(`Failed to create correction window: ${err.message}`),
  })
}

export function useEditSloTarget() {
  const queryClient = useQueryClient()
  return useMutation<TargetEditResponse, Error, { sloId: string; body: SloTargetUpdateBody }>({
    mutationFn: ({ sloId, body }) => api.patchSloTarget(sloId, body),
    onSuccess: (data) => {
      const type = data.slo.slo_type
      toast.success(`Target updated: ${formatSloTarget(type, data.previous_target)} → ${formatSloTarget(type, data.slo.target)}`)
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
