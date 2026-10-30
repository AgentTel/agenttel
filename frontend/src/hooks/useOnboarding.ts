import { useQuery, useQueryClient } from '@tanstack/react-query'
import { api, TelemetryVerification } from '../api/client'

/**
 * What the server sees arriving (the first span, services sending, keys turned
 * away), polled while a first-run screen is open: every 5 seconds by default.
 */
export function useTelemetryVerification(enabled: boolean, intervalMs = 5000) {
  return useQuery<TelemetryVerification>({
    queryKey: ['onboarding', 'verify-telemetry'],
    queryFn: () => api.verifyTelemetry(),
    enabled,
    refetchInterval: enabled ? intervalMs : false,
    staleTime: 3000,
    // A failed check (503 telemetry_check_unavailable) shows at once, not after about
    // 19 s of default retries; the next poll tries again anyway
    retry: false,
  })
}

/**
 * The "first-app" ingest key, made the first time an admin opens Home or Connect
 * your app before any data has arrived (M1, M7). The POST is idempotent: once the
 * key exists it returns it, with `raw_key` until its first span or 24 hours.
 * Fetched once per visit; enable it only for an admin, never in the live demo.
 */
export function useFirstAppKey(enabled: boolean) {
  const queryClient = useQueryClient()
  return useQuery({
    queryKey: ['onboarding', 'first-app-key'],
    queryFn: async () => {
      const key = await api.createFirstAppKey()
      // The keys table lists it from now on
      if (key.created) void queryClient.invalidateQueries({ queryKey: ['ingestionKeys'] })
      return key
    },
    enabled,
    staleTime: Infinity,
    refetchInterval: false,
    refetchOnWindowFocus: false,
    retry: false,
  })
}
