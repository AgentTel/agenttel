import { useQuery } from '@tanstack/react-query'
import { api } from '@/api/client'

/** Who is signed in, and whether they're the platform admin. One copy for every screen that asks. */
export function useMe() {
  return useQuery({ queryKey: ['auth', 'me'], queryFn: api.getMe, retry: false, staleTime: 60_000 })
}
