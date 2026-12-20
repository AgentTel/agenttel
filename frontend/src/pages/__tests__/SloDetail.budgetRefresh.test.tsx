import { afterEach, beforeEach, describe, it, expect, vi } from 'vitest'
import { act, render, screen, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { api, type SloAgentInsights, type SloBudgetHistory, type SloBudgetInfo, type SloInfo } from '@/api/client'
import { WriteAccessProvider } from '@/ui'

// "Error budget left" reads its history again every minute on its own (useSloBudgetHistory), whatever the top bar's range
// does. A read that fails leaves the card's failed state and Try again on screen through the reads after it, with nobody
// touching anything, and no read moves focus. The card's real read, from api.getSloBudgetHistory; the page's others are
// given.

const NOW = Date.UTC(2026, 10, 12, 16)
const slo: SloInfo = {
  id: 'slo-1',
  name: 'checkout-availability',
  service_name: 'checkout',
  operation_name: 'POST /checkout',
  slo_type: 'availability',
  target: 0.99,
  objective: 0.99,
  threshold_ms: null,
  statement: '99% availability',
  statement_short: '99%',
  bad_noun: 'failed requests',
  window_days: 30,
  created_by: 'slo-agent',
}
const budget: SloBudgetInfo['budget'] = { budget_remaining: 0.7, burn_rate: 0.2, sli: 0.997, status: 'healthy', status_reason: 'within_target' }
const historyOf = (left: number) =>
  ({ slo_id: 'slo-1', window_days: 30, step_seconds: 21_600, covered_from: null, points: [{ at: new Date(NOW).toISOString(), budget_remaining: left, partial: false }] }) as unknown as SloBudgetHistory

vi.mock('@/hooks/useSlos', async importOriginal => {
  const still = { isLoading: true, isError: false, error: null, errorUpdatedAt: 0, refetch: vi.fn() }
  return {
    ...(await importOriginal<typeof import('@/hooks/useSlos')>()),
    useSloBudget: () => ({ ...still, isLoading: false, data: { slo, budget } }),
    useSloStatusHistory: () => still,
    useSloStatusHistoryInRange: () => still,
    useSloSeries: () => still,
  }
})
vi.mock('@/hooks/useSloAgent', () => ({
  useEditSloTarget: () => ({ mutate: vi.fn(), isPending: false }),
  useSloCorrectionWindows: () => ({ data: [] }),
  useCreateCorrectionWindow: () => ({ mutate: vi.fn(), isPending: false, error: null, reset: vi.fn() }),
  useRemoveCorrectionWindow: () => ({ mutate: vi.fn(), isPending: false }),
}))
vi.mock('@/hooks/useDeployments', () => ({ useDeployments: () => ({ data: [] }) }))
vi.mock('@/contexts/ThemeContext', () => ({ useTheme: () => ({ resolvedTheme: 'light' }) }))
vi.mock('echarts-for-react/lib/core', () => ({ default: () => null }))

import { SloDetail } from '../SloDetail'

describe('Error budget left, its read every minute, nobody touching anything', () => {
  beforeEach(() => {
    vi.useFakeTimers({ now: NOW, toFake: ['setTimeout', 'clearTimeout', 'setInterval', 'clearInterval', 'Date'] })
    vi.spyOn(api, 'getAgentInsights').mockResolvedValue({ agent: { config: { params: {} } }, recommendations: [] } as unknown as SloAgentInsights)
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  const card = () => screen.getByRole('heading', { name: 'Error budget left' }).closest('.rounded-token') as HTMLElement
  const busy = () => card().querySelector('[aria-busy="true"]')
  const retry = () => within(card()).getByRole('button', { name: 'Try again' })

  /** The page, each read of the budget's history waiting until the test answers it. */
  async function page() {
    const answers: { fail: () => void; ok: () => void }[] = []
    const getHistory = vi.spyOn(api, 'getSloBudgetHistory').mockImplementation(
      () => new Promise((resolve, reject) => answers.push({ fail: () => reject(new Error('Server error')), ok: () => resolve(historyOf(0.7)) })),
    )
    render(
      <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
        <WriteAccessProvider readOnlyDemo={false} role="operator">
          <MemoryRouter initialEntries={['/slos/slo-1']}>
            <Routes>
              <Route path="/slos/:sloId" element={<SloDetail />} />
            </Routes>
          </MemoryRouter>
        </WriteAccessProvider>
      </QueryClientProvider>,
    )
    const answer = async (how: 'fail' | 'ok') => {
      await act(() => vi.advanceTimersByTimeAsync(10))
      const next = answers.shift()
      expect(next).toBeDefined()
      await act(async () => {
        next![how]()
        await vi.advanceTimersByTimeAsync(10)
      })
    }
    const aMinute = () => act(() => vi.advanceTimersByTimeAsync(60_000))
    return { getHistory, answer, aMinute }
  }

  it.each([
    ['its first read failing', async (answer: (how: 'fail' | 'ok') => Promise<void>) => answer('fail')],
    [
      'a refresh failing after its figures came in',
      async (answer: (how: 'fail' | 'ok') => Promise<void>, aMinute: () => Promise<void>) => {
        await answer('ok')
        expect(within(card()).queryByRole('button', { name: 'Try again' })).toBeNull()
        await aMinute()
        await answer('fail')
      },
    ],
  ])('%s, focus on Try again: each read after it keeps the failed state on screen, and nothing calls focus()', async (_, fails) => {
    const { getHistory, answer, aMinute } = await page()
    await fails(answer, aMinute as () => Promise<void>)
    const button = retry()
    act(() => button.focus())
    const focus = vi.spyOn(HTMLElement.prototype, 'focus')
    const before = getHistory.mock.calls.length
    for (let i = 1; i <= 3; i++) {
      // The read on its way: still failed, the same Try again, with focus
      await aMinute()
      expect(getHistory).toHaveBeenCalledTimes(before + i)
      expect(busy()).toBeNull()
      expect(card()).toHaveTextContent("Couldn't load this chart. Server error. Try again")
      expect(retry()).toBe(button)
      expect(button).toHaveFocus()
      // And failing again
      await answer('fail')
      expect(busy()).toBeNull()
      expect(retry()).toBe(button)
      expect(button).toHaveFocus()
    }
    expect(focus).not.toHaveBeenCalled()
  })
})
