import { useQuery } from '@tanstack/react-query'
import { api, TelemetryVerification } from '../api/client'

/**
 * Polls the telemetry verification endpoint every 5 seconds while enabled.
 * Used during onboarding step 3 to show real-time data flow status.
 */
export function useTelemetryVerification(enabled: boolean) {
  return useQuery<TelemetryVerification>({
    queryKey: ['onboarding', 'verify-telemetry'],
    queryFn: () => api.verifyTelemetry(),
    enabled,
    refetchInterval: enabled ? 5000 : false,
    staleTime: 3000,
  })
}
