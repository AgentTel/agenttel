import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { api } from '../api/client'

export function useAgents() {
  return useQuery({ queryKey: ['agents'], queryFn: api.listAgents, refetchInterval: 15000 })
}

export function useAgent(id: string) {
  return useQuery({ queryKey: ['agents', id], queryFn: () => api.getAgent(id) })
}

export function useStartAgent() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (id: string) => api.startAgent(id),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['agents'] })
      qc.invalidateQueries({ queryKey: ['agent-insights'] })
    },
  })
}

export function useStopAgent() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (id: string) => api.stopAgent(id),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['agents'] })
      qc.invalidateQueries({ queryKey: ['agent-insights'] })
    },
  })
}
