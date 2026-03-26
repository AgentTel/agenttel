import { useQuery, useQueries, useMutation, useQueryClient } from '@tanstack/react-query'
import { api } from '../api/client'

export function useSlos(options?: { refetchInterval?: number }) {
  return useQuery({ queryKey: ['slos'], queryFn: api.listSlos, ...options })
}

export function useSloBudget(sloId: string) {
  return useQuery({
    queryKey: ['slo-budget', sloId],
    queryFn: () => api.getSlobudget(sloId),
    enabled: !!sloId,
    refetchInterval: 30000,
  })
}

export function useUpdateSlo() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: ({ id, body }: { id: string; body: { target?: number; window_days?: number } }) =>
      api.updateSlo(id, body),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['slos'] })
      qc.invalidateQueries({ queryKey: ['slo-budget'] })
    },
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
