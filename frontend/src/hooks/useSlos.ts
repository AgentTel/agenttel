import { useQuery } from '@tanstack/react-query'
import { api } from '../api/client'

export function useSlos() {
  return useQuery({ queryKey: ['slos'], queryFn: api.listSlos })
}

export function useSloBudget(sloId: string) {
  return useQuery({
    queryKey: ['slo-budget', sloId],
    queryFn: () => api.getSlobudget(sloId),
    enabled: !!sloId,
  })
}

export function useSloProposals() {
  return useQuery({ queryKey: ['proposals'], queryFn: api.listProposals })
}
