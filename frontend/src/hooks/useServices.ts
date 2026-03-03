import { useQuery } from '@tanstack/react-query'
import { api } from '../api/client'

export function useServices() {
  return useQuery({ queryKey: ['services'], queryFn: api.listServices })
}

export function useService(name: string) {
  return useQuery({
    queryKey: ['services', name],
    queryFn: () => api.getService(name),
    enabled: !!name,
  })
}
