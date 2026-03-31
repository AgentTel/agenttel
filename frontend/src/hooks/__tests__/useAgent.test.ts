import { describe, it, expect, vi } from 'vitest'
import { renderHook, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { createElement } from 'react'

vi.mock('../../api/client', () => ({
  api: {
    fetchAgent: vi.fn(),
  },
}))

import { api } from '../../api/client'
import { useAgent } from '../useAgent'

function createWrapper() {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false, gcTime: 0 } },
  })
  return ({ children }: { children: React.ReactNode }) =>
    createElement(QueryClientProvider, { client: queryClient }, children)
}

const mockAgent = {
  id: 'slo-agent',
  name: 'SLO Agent',
  description: 'Manages SLOs',
  status: 'running',
  config: { loop_interval_seconds: 30, policy: 'auto', enabled: true },
  last_run: '2026-03-26T10:00:00Z',
  recent_actions: [],
}

describe('useAgent', () => {
  it('returns loading state initially', () => {
    vi.mocked(api.fetchAgent).mockReturnValue(new Promise(() => {})) // never resolves
    const { result } = renderHook(() => useAgent('slo-agent'), { wrapper: createWrapper() })
    expect(result.current.isLoading).toBe(true)
  })

  it('returns agent data on success', async () => {
    vi.mocked(api.fetchAgent).mockResolvedValue(mockAgent as any)
    const { result } = renderHook(() => useAgent('slo-agent'), { wrapper: createWrapper() })
    await waitFor(() => expect(result.current.isSuccess).toBe(true))
    expect(result.current.data?.id).toBe('slo-agent')
    expect(result.current.data?.name).toBe('SLO Agent')
  })

  it('returns error state on failure', async () => {
    vi.mocked(api.fetchAgent).mockRejectedValue(new Error('Network error'))
    const { result } = renderHook(() => useAgent('slo-agent'), { wrapper: createWrapper() })
    await waitFor(() => expect(result.current.isError).toBe(true))
    expect(result.current.error).toBeTruthy()
  })

  it('does not fetch when agentId is undefined', () => {
    vi.mocked(api.fetchAgent).mockResolvedValue(mockAgent as any)
    const { result } = renderHook(() => useAgent(undefined), { wrapper: createWrapper() })
    expect(result.current.fetchStatus).toBe('idle')
  })

  it('calls fetchAgent with correct id', async () => {
    vi.mocked(api.fetchAgent).mockResolvedValue(mockAgent as any)
    renderHook(() => useAgent('slo-agent'), { wrapper: createWrapper() })
    await waitFor(() => expect(api.fetchAgent).toHaveBeenCalledWith('slo-agent'))
  })
})
