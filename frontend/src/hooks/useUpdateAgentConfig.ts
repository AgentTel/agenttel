import { useMutation, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'
import { api } from '../api/client'

export function useUpdateAgentConfig(agentId: string) {
  const queryClient = useQueryClient()

  return useMutation({
    mutationFn: (config: Partial<{ policy: string; loop_interval_seconds: number; enabled: boolean; params: Record<string, string | number | boolean> }>) =>
      api.patchAgentConfig(agentId, config),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['agent', agentId] })
      queryClient.invalidateQueries({ queryKey: ['agents'] })
      toast.success('Configuration saved')
    },
    onError: (err: Error) => {
      toast.error(err.message || 'Failed to save configuration')
    },
  })
}
