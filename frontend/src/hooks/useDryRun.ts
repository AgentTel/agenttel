import { useMutation } from '@tanstack/react-query'
import { toast } from 'sonner'
import { api } from '../api/client'

export function useDryRun(agentId: string) {
  return useMutation({
    mutationFn: () => api.dryRunAgent(agentId),
    onSuccess: (data) => {
      const count = data.proposed_actions?.length ?? 0
      toast.success(`Dry run complete: ${count} proposed action${count !== 1 ? 's' : ''}`)
    },
    onError: (err: Error) => {
      toast.error(err.message || 'Dry run failed')
    },
  })
}
