import { useQuery } from '@tanstack/react-query'
import { api } from '../api/client'

export interface Deployment {
  id: string
  service_name: string
  version: string
  deployed_at: string
  deployed_by?: string
  commit_sha?: string
  environment: string
}

export function useDeployments(serviceName?: string, from?: string, to?: string) {
  return useQuery({
    queryKey: ['deployments', serviceName, from, to],
    queryFn: () => api.listDeployments({ service_name: serviceName, from, to }),
    enabled: !!serviceName,
    refetchInterval: 60_000,
  })
}
