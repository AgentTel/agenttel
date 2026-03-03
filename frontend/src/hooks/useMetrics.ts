import { useQuery } from '@tanstack/react-query'
import { api } from '../api/client'

export function useMetricsSummary(serviceName: string) {
  return useQuery({
    queryKey: ['metrics', 'summary', serviceName],
    queryFn: () => api.getMetricsSummary(serviceName),
    enabled: !!serviceName,
    refetchInterval: 30_000,
  })
}

export function useTimeseries(
  service: string,
  operation: string,
  metric: string,
  start: string,
  end: string,
  resolution?: string,
) {
  return useQuery({
    queryKey: ['metrics', 'timeseries', service, operation, metric, start, end, resolution],
    queryFn: () => api.getTimeseries(service, operation, metric, start, end, resolution),
    enabled: !!service && !!operation && !!metric && !!start && !!end,
    refetchInterval: 30_000,
  })
}

export function useHealthScores() {
  return useQuery({
    queryKey: ['health', 'scores'],
    queryFn: api.getHealthScores,
    refetchInterval: 30_000,
  })
}

export function useHealthScore(service: string) {
  return useQuery({
    queryKey: ['health', 'score', service],
    queryFn: () => api.getHealthScore(service),
    enabled: !!service,
    refetchInterval: 15_000,
  })
}

export function useHealthTrend(service: string, hours: number) {
  return useQuery({
    queryKey: ['health', 'trend', service, hours],
    queryFn: () => api.getHealthTrend(service, hours),
    enabled: !!service,
    refetchInterval: 30_000,
  })
}
