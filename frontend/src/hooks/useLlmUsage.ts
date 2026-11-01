import { useQuery } from '@tanstack/react-query'

const BASE_URL = '/api/llm/usage'

interface ApiResponse<T> {
  data: T
  error: string | null
}

async function fetchLlm<T>(path: string): Promise<T> {
  const token = localStorage.getItem('agenttel_token')
  const headers: Record<string, string> = { 'Content-Type': 'application/json' }
  if (token) {
    headers['Authorization'] = `Bearer ${token}`
  }
  const res = await fetch(`${BASE_URL}${path}`, { headers })
  if (!res.ok) {
    if (res.status === 401) {
      localStorage.removeItem('agenttel_token')
      if (window.location.pathname !== '/login' && window.location.pathname !== '/signup') {
        window.location.href = '/login'
      }
    }
    const errorBody = await res.json().catch(() => ({}))
    throw new Error(errorBody.detail || `API error: ${res.status}`)
  }
  const envelope = (await res.json()) as ApiResponse<T>
  if (envelope.error) {
    throw new Error(envelope.error)
  }
  return envelope.data
}

// --- Types ---

export interface LlmUsageSummary {
  total_calls: number
  total_cost_usd: number
  total_input_tokens: number
  total_output_tokens: number
  total_tokens: number
  avg_latency_ms: number
  successful_calls: number
  failed_calls: number
  /** Percent (0-100) of the calls that succeeded; null with no calls. */
  success_rate?: number | null
  /** Calls and cost from the 1st of this month, UTC. */
  month_to_date_calls?: number
  month_to_date_cost_usd?: number
}

export interface LlmUsageByAgent {
  agent_id: string
  call_count: number
  total_cost_usd: number
  total_tokens: number
}

export interface LlmUsageByModel {
  model: string
  provider: string
  call_count: number
  total_cost_usd: number
  total_tokens: number
}

export interface LlmUsageDaily {
  date: string
  call_count: number
  total_cost_usd: number
  total_tokens: number
}

export interface LlmUsageRecord {
  id: string
  created_at: string
  agent_id: string
  model: string
  provider: string
  input_tokens: number
  output_tokens: number
  total_tokens: number
  cost_usd: number
  latency_ms: number
  success: boolean
  action_type?: string
}

// --- Hooks ---

/** `since` (ISO): count from then, not all time. */
function sinceQuery(since?: string): string {
  return since ? `?since=${encodeURIComponent(since)}` : ''
}

export function useLlmUsageSummary(since?: string) {
  return useQuery({
    queryKey: ['llmUsage', 'summary', since],
    queryFn: () => fetchLlm<LlmUsageSummary>(`/summary${sinceQuery(since)}`),
    refetchInterval: 30000,
  })
}

export function useLlmUsageByAgent(since?: string) {
  return useQuery({
    queryKey: ['llmUsage', 'byAgent', since],
    queryFn: () => fetchLlm<LlmUsageByAgent[]>(`/by-agent${sinceQuery(since)}`),
    refetchInterval: 30000,
  })
}

export function useLlmUsageByModel() {
  return useQuery({
    queryKey: ['llmUsage', 'byModel'],
    queryFn: () => fetchLlm<LlmUsageByModel[]>('/by-model'),
    refetchInterval: 30000,
  })
}

export function useLlmUsageDaily() {
  return useQuery({
    queryKey: ['llmUsage', 'daily'],
    queryFn: () => fetchLlm<LlmUsageDaily[]>('/daily'),
    refetchInterval: 60000,
  })
}

export function useLlmUsageList(params?: { agent_id?: string; limit?: number }) {
  const searchParams = new URLSearchParams()
  if (params?.agent_id) searchParams.set('agent_id', params.agent_id)
  if (params?.limit) searchParams.set('limit', String(params.limit))
  const qs = searchParams.toString()
  const path = qs ? `?${qs}` : ''

  return useQuery({
    queryKey: ['llmUsage', 'list', params?.agent_id, params?.limit],
    queryFn: () => fetchLlm<LlmUsageRecord[]>(path),
    refetchInterval: 15000,
  })
}

// --- Optimization stats ---

export interface OptimizationAgentStats {
  cycles_total: number
  cycles_skipped_pct: number
  cycles_heuristic_pct: number
  cycles_llm_pct: number
  prompt_cache_hit_rate: number
  response_cache_hit_rate: number
  total_tokens_sent: number
}

async function fetchOptimization<T>(path: string): Promise<T> {
  const token = localStorage.getItem('agenttel_token')
  const headers: Record<string, string> = { 'Content-Type': 'application/json' }
  if (token) {
    headers['Authorization'] = `Bearer ${token}`
  }
  const res = await fetch(`/api/llm${path}`, { headers })
  if (!res.ok) throw new Error(`API error: ${res.status}`)
  const envelope = (await res.json()) as ApiResponse<T>
  if (envelope.error) throw new Error(envelope.error)
  return envelope.data
}

export function useLlmOptimizationStats() {
  return useQuery({
    queryKey: ['llmUsage', 'optimization'],
    queryFn: () => fetchOptimization<Record<string, OptimizationAgentStats>>('/optimization'),
    refetchInterval: 30000,
  })
}
