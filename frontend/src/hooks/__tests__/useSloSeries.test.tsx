import { afterEach, beforeEach, describe, it, expect, vi, type MockInstance } from 'vitest'
import { act, renderHook } from '@testing-library/react'
import { QueryClient, QueryClientProvider, focusManager } from '@tanstack/react-query'
import type { ReactNode } from 'react'
import { api, type SloSeries } from '@/api/client'
import { useSloSeries } from '../useSlos'

// The SLO charts refresh every 30 s, but hold still while a drill-down panel is open on them, so the
// picked bucket doesn't move or change under the panel.

const SERIES: SloSeries = {
  slo_id: 'slo-1',
  from: '2026-11-11T16:00:00Z',
  to: '2026-11-12T16:02:13Z',
  step_seconds: 900,
  as_of: '2026-11-12T16:02:13Z',
  resolution_seconds: 60,
  settle_seconds: 300,
  slo_updated_at: null,
  covered_from: null,
  buckets: [],
}

let fetches: MockInstance<typeof api.getSloSeries>

beforeEach(() => {
  vi.useFakeTimers()
  fetches = vi.spyOn(api, 'getSloSeries').mockResolvedValue(SERIES)
})
afterEach(() => {
  vi.useRealTimers()
  vi.restoreAllMocks()
  focusManager.setFocused(undefined)
})

function renderSeries(frozen: boolean) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  const wrapper = ({ children }: { children: ReactNode }) => <QueryClientProvider client={client}>{children}</QueryClientProvider>
  const hook = renderHook(({ frozen: f }) => useSloSeries('slo-1', { from: 'now-24h', to: 'now' }, { frozen: f }), {
    wrapper,
    initialProps: { frozen },
  })
  return hook
}

const wait = (ms: number) => act(() => vi.advanceTimersByTimeAsync(ms))

describe('useSloSeries', () => {
  it('refreshes every 30 s', async () => {
    renderSeries(false)
    await wait(0)
    expect(fetches).toHaveBeenCalledTimes(1)
    await wait(30_000)
    expect(fetches).toHaveBeenCalledTimes(2)
  })

  it('holds still while a panel is open, and refreshes again once it closes', async () => {
    const { rerender, result } = renderSeries(true)
    await wait(0)
    expect(result.current.data).toEqual(SERIES)
    await wait(90_000)
    expect(fetches).toHaveBeenCalledTimes(1)

    rerender({ frozen: false })
    await wait(30_000)
    expect(fetches).toHaveBeenCalledTimes(2)
  })

  it('does not refresh when the window takes focus again while frozen', async () => {
    renderSeries(true)
    await wait(0)
    act(() => {
      focusManager.setFocused(false)
      focusManager.setFocused(true)
    })
    await wait(0)
    expect(fetches).toHaveBeenCalledTimes(1)
  })
})
