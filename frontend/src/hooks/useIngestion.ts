import { useQuery, useMutation, useQueryClient } from '@tanstack/react-query'
import { api } from '../api/client'

export function useIngestionKeys() {
  return useQuery({
    queryKey: ['ingestionKeys'],
    queryFn: () => api.listIngestionKeys(),
    refetchInterval: 30000,
  })
}

export function useIngestionStats() {
  return useQuery({
    queryKey: ['ingestionStats'],
    queryFn: () => api.getIngestionStats(),
    refetchInterval: 10000,
  })
}

export function useCreateIngestionKey() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (params: { name: string; client_name: string; environment: string }) =>
      api.createIngestionKey(params),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['ingestionKeys'] })
    },
  })
}

export function useRevokeIngestionKey() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (keyId: string) => api.revokeIngestionKey(keyId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['ingestionKeys'] })
    },
  })
}

/** Rotate: a new key, shown once; the old one keeps working for the grace period (24 h). */
export function useRotateIngestionKey() {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (keyId: string) => api.rotateKey(keyId),
    onSuccess: () => {
      queryClient.invalidateQueries({ queryKey: ['ingestionKeys'] })
    },
  })
}
