import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { api } from '../api/client'

export function useAgentInsights(agentId: string, options?: { refetchInterval?: number }) {
  return useQuery({
    queryKey: ['agent-insights', 'slo', agentId],
    queryFn: () => api.getAgentInsights(agentId),
    enabled: !!agentId,
    refetchInterval: options?.refetchInterval ?? 15_000,
  })
}

export function useErrorBudgetAgentInsights(agentId: string, options?: { refetchInterval?: number }) {
  return useQuery({
    queryKey: ['agent-insights', 'error-budget', agentId],
    queryFn: () => api.getErrorBudgetAgentInsights(agentId),
    enabled: !!agentId,
    refetchInterval: options?.refetchInterval ?? 15_000,
  })
}

export function useAgentEvents() {
  return useQuery({
    queryKey: ['agent-events'],
    queryFn: () => api.getAgentEvents(),
    refetchInterval: 10_000,
  })
}

export function useAcceptProposal() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (proposalId: string) => api.acceptProposal(proposalId),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['agent-insights'] })
      qc.invalidateQueries({ queryKey: ['slos'] })
      qc.invalidateQueries({ queryKey: ['proposals'] })
    },
  })
}

export function useAcceptAllProposals() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: () => api.acceptAllProposals(),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['agent-insights'] })
      qc.invalidateQueries({ queryKey: ['slos'] })
      qc.invalidateQueries({ queryKey: ['proposals'] })
    },
  })
}

export function useRejectProposal() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: ({ proposalId, reason }: { proposalId: string; reason?: string }) =>
      api.rejectProposal(proposalId, reason),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['agent-insights'] })
      qc.invalidateQueries({ queryKey: ['proposals'] })
    },
  })
}

export function useUpdateProposal() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: ({ proposalId, proposed_target }: { proposalId: string; proposed_target: number }) =>
      api.updateProposal(proposalId, proposed_target),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['agent-insights'] })
      qc.invalidateQueries({ queryKey: ['proposals'] })
    },
  })
}

export function useBenchmarks() {
  return useQuery({
    queryKey: ['benchmarks'],
    queryFn: () => api.getBenchmarks(),
    staleTime: 60 * 60 * 1000, // benchmarks don't change — cache 1h
  })
}

export function useGenerateReport() {
  const qc = useQueryClient()
  return useMutation({
    mutationFn: (agentId: string) => api.generateSloReport(agentId),
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['agent-insights'] })
    },
  })
}
