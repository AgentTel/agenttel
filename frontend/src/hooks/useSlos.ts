import { useQuery } from '@tanstack/react-query'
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

export function useSloProposals(options?: { refetchInterval?: number }) {
  return useQuery({ queryKey: ['proposals'], queryFn: api.listProposals, ...options })
}
