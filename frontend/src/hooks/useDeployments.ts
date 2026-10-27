import { useQuery } from '@tanstack/react-query'
import { api } from '../api/client'

export type { Deployment } from '../api/client'

export function useDeployments(serviceName?: string, from?: string, to?: string) {
  return useQuery({
    queryKey: ['deployments', serviceName, from, to],
    queryFn: () => api.listDeployments({ service: serviceName, from, to }),
    enabled: !!serviceName,
    refetchInterval: 60_000,
  })
}
