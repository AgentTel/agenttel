import { describe, it, expect, vi, beforeEach } from 'vitest'
import { renderHook, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ReactNode } from 'react'

const { patchSloTarget, toast } = vi.hoisted(() => ({
  patchSloTarget: vi.fn(),
  toast: { success: vi.fn(), error: vi.fn() },
}))
vi.mock('../../api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('../../api/client')>()
  return { ...actual, api: { ...actual.api, patchSloTarget } }
})
vi.mock('sonner', () => ({ toast }))

import { useEditSloTarget } from '../useSloAgent'

function setup() {
  const client = new QueryClient({ defaultOptions: { mutations: { retry: false } } })
  const invalidated = vi.spyOn(client, 'invalidateQueries')
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>
  const { result } = renderHook(() => useEditSloTarget(), { wrapper })
  return { result, invalidated }
}

describe('useEditSloTarget (#110)', () => {
  beforeEach(() => vi.clearAllMocks())

  it('reports a latency target in milliseconds, not as a percentage', async () => {
    patchSloTarget.mockResolvedValue({ slo: { slo_type: 'latency', target: 300 }, previous_target: 200, impact_forecast: {} })
    const { result } = setup()
    result.current.mutate({ sloId: 's1', body: { target: 300, reason: 'test' } })
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Target updated: 200 ms → 300 ms'))
    expect(patchSloTarget).toHaveBeenCalledWith('s1', { target: 300, reason: 'test' })
  })

  it('refreshes the Active SLOs list so the new target shows at once', async () => {
    patchSloTarget.mockResolvedValue({ slo: { slo_type: 'availability', target: 0.995 }, previous_target: 0.999, impact_forecast: {} })
    const { result, invalidated } = setup()
    result.current.mutate({ sloId: 's1', body: { target: 0.995, reason: 'test' } })
    await waitFor(() => expect(toast.success).toHaveBeenCalledWith('Target updated: 99.90% → 99.50%'))
    expect(invalidated).toHaveBeenCalledWith({ queryKey: ['slos-paginated'] })
  })

  it('says when saving fails', async () => {
    patchSloTarget.mockRejectedValue(new Error('Latency target must be positive'))
    const { result } = setup()
    result.current.mutate({ sloId: 's1', body: { target: -1, reason: 'test' } })
    await waitFor(() => expect(toast.error).toHaveBeenCalledWith('Failed to update target: Latency target must be positive'))
  })
})
