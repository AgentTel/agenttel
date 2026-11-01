import { describe, it, expect, vi, beforeEach } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { api, ResponseError, type BurnWindow, type CorrectionWindowInfo, type SloBudgetInfo, type SloInfo, type SloSeries, type StatusHistoryResponse } from '@/api/client'
import { WriteAccessProvider } from '@/ui'

// The SLO page (mock 3): the answer row from the API's status, the status bar and
// charts over the top bar's range, and Modify target in the SLO's own unit.

const NOW = Date.now()
const H = 3_600_000

const checkout: SloInfo = {
  id: 'slo-1',
  name: 'checkout-availability',
  service_name: 'checkout',
  operation_name: 'POST /checkout',
  slo_type: 'availability',
  target: 0.9789,
  statement: '97.89% availability',
  window_days: 30,
  created_by: 'slo-agent',
}

const mutate = vi.fn()
let budgetResult: { data?: SloBudgetInfo; isLoading: boolean; isError: boolean; error?: Error | null; refetch: () => void }
let history: StatusHistoryResponse
let series: SloSeries
let corrections: CorrectionWindowInfo[]
const historyRange = vi.fn()
let seriesQuery: { data?: unknown; error?: Error | null }
let burnDownQuery: { data?: unknown; error?: Error | null }
let historyQuery: { data?: unknown; isError?: boolean }

vi.mock('@/hooks/useSlos', () => ({
  useSloBudget: () => budgetResult,
  useSloStatusHistory: () => ({ data: history, isLoading: false, isError: false, refetch: vi.fn() }),
  useSloStatusHistoryInRange: (_id: string, range: unknown) => {
    historyRange(range)
    return { data: history, isLoading: false, isError: false, refetch: vi.fn(), ...historyQuery }
  },
  useSloSeries: () => ({ data: series, isLoading: false, error: null, refetch: vi.fn(), ...seriesQuery }),
  useSloBudgetHistory: () => ({
    data: {
      slo_id: 'slo-1',
      window_days: 30,
      step_seconds: 21_600,
      covered_from: null,
      points: [{ at: new Date(NOW).toISOString(), budget_remaining: 0.749, partial: false }],
    },
    isLoading: false,
    error: null,
    refetch: vi.fn(),
    ...burnDownQuery,
  }),
}))
vi.mock('@/hooks/useSloAgent', () => ({
  useEditSloTarget: () => ({ mutate, isPending: false }),
  useSloCorrectionWindows: () => ({ data: corrections }),
}))
const { toastDone, toastFailed } = vi.hoisted(() => ({ toastDone: vi.fn(), toastFailed: vi.fn() }))
vi.mock('@/ui/toast', async importOriginal => ({ ...(await importOriginal<typeof import('@/ui/toast')>()), toastDone, toastFailed }))
vi.mock('@/hooks/useDeployments', () => ({ useDeployments: () => ({ data: [] }) }))
vi.mock('@/contexts/ThemeContext', () => ({ useTheme: () => ({ resolvedTheme: 'light' }) }))
vi.mock('echarts-for-react/lib/core', () => ({ default: () => null }))

import { SloDetail } from '../SloDetail'

const row = (over: Partial<BurnWindow>): BurnWindow => ({
  severity: 'critical',
  long_window_hours: 1,
  short_window_minutes: 5,
  threshold: 14.4,
  budget_consumed_pct: 2,
  long_burn_rate: 0.31,
  short_burn_rate: 0.2,
  firing: false,
  covered: true,
  enough_traffic: true,
  ...over,
})

const burnCells = (name: string) => {
  const table = screen.getByRole('table', { name: 'Burn-rate alerts' })
  return within(within(table).getByRole('row', { name: new RegExp(name) })).getAllByRole('cell')
}

function withBudget(budget: SloBudgetInfo['budget'], slo: SloInfo = checkout) {
  budgetResult = { data: { slo, budget }, isLoading: false, isError: false, refetch: vi.fn() }
}

function Where() {
  const { search } = useLocation()
  return <span data-testid="search">{search}</span>
}

function renderPage({ url = '/slos/slo-1', role = 'operator' }: { url?: string; role?: string } = {}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <WriteAccessProvider readOnlyDemo={false} role={role}>
        <MemoryRouter initialEntries={[url]}>
          <Routes>
            <Route path="/slos/:sloId" element={<><SloDetail /><Where /></>} />
            <Route path="/slos" element={<p>The SLO list</p>} />
          </Routes>
        </MemoryRouter>
      </WriteAccessProvider>
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  vi.restoreAllMocks()
  toastDone.mockClear()
  toastFailed.mockClear()
  mutate.mockClear()
  historyRange.mockClear()
  corrections = []
  seriesQuery = {}
  burnDownQuery = {}
  historyQuery = {}
  series = {
    slo_id: 'slo-1',
    from: new Date(NOW - 30 * 24 * H).toISOString(),
    to: new Date(NOW).toISOString(),
    step_seconds: 21_600,
    covered_from: null,
    buckets: [],
  }
  history = {
    slo_id: 'slo-1',
    period_start: new Date(NOW - 30 * 24 * H).toISOString(),
    period_end: new Date(NOW).toISOString(),
    segments: [{ start: new Date(NOW - 48 * H).toISOString(), end: new Date(NOW).toISOString(), status: 'healthy', avg_sli: 0.995 }],
    summary: { healthy_pct: 7, at_risk_pct: 0, breached_pct: 0, no_data_pct: 93, warning_pct: 0, critical_pct: 0 },
  }
  withBudget({
    budget_remaining: 0.749,
    burn_rate: 0.17,
    sli: 0.9947,
    status: 'healthy',
    status_reason: 'within_target',
    covered_from: new Date(NOW - 4.5 * 24 * H).toISOString(),
    exhaustion_hours: null,
  })
})

describe('SLO page', () => {
  it('titles the SLO by operation and type, and answers first', () => {
    renderPage()
    expect(screen.getByRole('heading', { level: 1, name: 'POST /checkout availability' })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'checkout' })).toHaveAttribute('href', '/services/checkout')
    expect(screen.getByText('97.89% availability · 30-day rolling · created by the SLO agent')).toBeInTheDocument()

    const answer = screen.getByRole('region', { name: 'Answer' })
    expect(within(answer).getByText('Healthy')).toBeInTheDocument()
    expect(within(answer).getByText('SLI, 30-day window')).toBeInTheDocument()
    expect(within(answer).getByText('99.47%')).toBeInTheDocument()
    expect(within(answer).getByText('74.9%')).toBeInTheDocument()
    expect(within(answer).getByText('Measured over the last 4.5 of 30 days')).toBeInTheDocument()
    expect(within(answer).getByText('Burn, last 1 h')).toBeInTheDocument()
    expect(within(answer).getByText('Runs out: not at this rate')).toBeInTheDocument()
    expect(within(answer).getByText('Healthy: the SLI is above target and no burn-rate alert is firing.')).toBeInTheDocument()
  })

  it('shows no burn rate when the last hour had no requests, never 0×', () => {
    withBudget({ budget_remaining: 0.749, burn_rate: null, sli: 0.9947, status: 'healthy', status_reason: 'within_target', exhaustion_hours: null })
    renderPage()
    const answer = screen.getByRole('region', { name: 'Answer' })
    expect(within(answer).getByText('Burn, last 1 h')).toBeInTheDocument()
    expect(within(answer).queryByText('0×')).not.toBeInTheDocument()
    expect(within(answer).getByText('No data')).toBeInTheDocument()
    expect(within(answer).getByText('Nothing counted in the last hour')).toBeInTheDocument()
  })

  it('shows No data with no budget, never a full one', () => {
    withBudget(null)
    renderPage()
    const answer = screen.getByRole('region', { name: 'Answer' })
    expect(within(answer).getAllByText('No data').length).toBeGreaterThan(0)
    expect(within(answer).getByText('Not measured')).toBeInTheDocument()
    expect(within(answer).queryByText(/100(\.0)?%/)).not.toBeInTheDocument()
    expect(screen.getByText(/^Nothing called POST \/checkout on checkout in the SLO window/)).toBeInTheDocument()
  })

  it('opens at the 24 hours while warming up, and says when budget warnings start', () => {
    withBudget({
      budget_remaining: 0.96,
      burn_rate: 0.09,
      sli: 0.9975,
      status: 'warming_up',
      warming_up: true,
      warming_up_until: new Date(NOW + 15 * H).toISOString(),
    })
    renderPage()
    expect(screen.getByText('Last 24 hours')).toBeInTheDocument()
    expect(screen.getByText('Runs out: too early to say')).toBeInTheDocument()
    expect(screen.getByText(/^9 of 24 h of history/)).toBeInTheDocument()
  })

  it('keeps the warm-up rules while an alert fires: the header says At risk, the figures stay unjudged', () => {
    withBudget({
      budget_remaining: 0,
      burn_rate: 609,
      sli: 0.4818,
      status: 'at_risk',
      status_reason: 'alert_firing',
      warming_up: true,
      warming_up_until: new Date(NOW + 21 * H).toISOString(),
      exhaustion_hours: 0,
    })
    history = {
      ...history,
      segments: [{ start: new Date(NOW - 2 * H).toISOString(), end: new Date(NOW).toISOString(), status: 'breached', avg_sli: 0.48 }],
    }
    renderPage()
    const answer = screen.getByRole('region', { name: 'Answer' })
    expect(within(answer).getByText('At risk')).toBeInTheDocument()
    expect(within(answer).getByText('Runs out: too early to say')).toBeInTheDocument()
    expect(within(answer).getByText('Over 3 h so far')).toBeInTheDocument()
    expect(within(answer).queryByText('Under target')).not.toBeInTheDocument()
    expect(within(answer).queryByText('Runs out: already spent')).not.toBeInTheDocument()
    expect(within(answer).getByText(/^Measured over the last 3 h · budget warnings start /)).toBeInTheDocument()
    // No budget tone: the figure reads in plain text, as DS6 has no zones while warming up
    expect(within(answer).getByText('0%')).toHaveClass('text-text')

    const bar = screen.getByRole('group', { name: /^POST \/checkout availability status, / })
    const cells = within(bar).getAllByRole('button').map(c => c.getAttribute('aria-label') ?? '')
    expect(cells.some(c => /Warming up/.test(c))).toBe(true)
    expect(cells.some(c => /Breached|At risk/.test(c))).toBe(false)
  })

  it('says less than 1 h in the first hour, never 0 h, and still counts 0 of 24', () => {
    withBudget({
      budget_remaining: 0.5,
      burn_rate: 20,
      sli: 0.9,
      status: 'warming_up',
      warming_up: true,
      warming_up_until: new Date(NOW + 23.75 * H).toISOString(),
    })
    renderPage()
    const answer = screen.getByRole('region', { name: 'Answer' })
    expect(within(answer).getByText('Over less than 1 h so far')).toBeInTheDocument()
    expect(within(answer).getByText(/^Measured over less than 1 h · budget warnings start /)).toBeInTheDocument()
    expect(within(answer).getByText('0 of 24 h of history · no budget warnings yet')).toBeInTheDocument()
    expect(within(answer).queryByText(/\b0 h so far|the last 0 h/)).not.toBeInTheDocument()
  })

  it('opens at the 24 hours when warming up with an alert firing, reading At risk', () => {
    withBudget({ budget_remaining: 0.9, burn_rate: 20, sli: 0.99, status: 'at_risk', warming_up: true })
    renderPage()
    expect(screen.getByText('Last 24 hours')).toBeInTheDocument()
    expect(within(screen.getByRole('region', { name: 'Answer' })).getByText('At risk')).toBeInTheDocument()
  })

  it('says the p99 is old in a quiet hour, not that it is the last hour', () => {
    const at = new Date(NOW - 5 * H).toISOString()
    withBudget({ budget_remaining: 0.9, burn_rate: null, p99_ms: 659, p99_at: at, status: 'healthy' }, { ...checkout, slo_type: 'latency', target: 725 })
    renderPage()
    expect(screen.getByText('p99, last hour with requests')).toBeInTheDocument()
    expect(screen.queryByText('p99, last hour')).not.toBeInTheDocument()
    expect(screen.getByText(/^Healthy: the most recent hour with requests \(.*\) had a p99 of 659 ms/)).toBeInTheDocument()
  })

  it('says Out of date, and from when, never Not measured', () => {
    const budget = { budget_remaining: 0.7, burn_rate: 0.4, sli: 0.99, status: 'stale' as const, stale_since: new Date(NOW - H).toISOString(), computed_at: new Date(NOW - 2 * H).toISOString() }
    withBudget({ ...budget, burn_windows: [row({})] })
    renderPage()
    const answer = screen.getByRole('region', { name: 'Answer' })
    expect(within(answer).getByText('Out of date')).toBeInTheDocument()
    expect(within(answer).getByText(/^Figures from /)).toBeInTheDocument()
    expect(within(answer).getByText('Runs out: figures out of date')).toBeInTheDocument()
    expect(within(answer).queryByText(/not measured/i)).not.toBeInTheDocument()
    expect(screen.getByText(/the rows the agent alerts on · figures from /)).toBeInTheDocument()
  })

  it('draws the burn-down and burn chart for availability, and the range says the burn-down ignores it', () => {
    renderPage()
    expect(screen.getByRole('heading', { name: 'Error budget left' })).toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'Burn rate' })).toBeInTheDocument()
    expect(screen.getByText('always the 30-day SLO window')).toBeInTheDocument()
    expect(screen.getByText('· the burn-down always shows the 30-day window')).toBeInTheDocument()
    expect(historyRange).toHaveBeenCalledWith({ from: 'now-30d', to: 'now' })
  })

  it('keeps a drawn chart when a refresh fails', () => {
    seriesQuery = { error: new Error('API error: 503') }
    burnDownQuery = { error: new Error('API error: 503') }
    renderPage()
    expect(screen.queryByText(/Couldn't load this chart/)).not.toBeInTheDocument()
    expect(screen.getByRole('img', { name: /^Error budget left of / })).toBeInTheDocument()
  })

  it('says a chart could not load when there is nothing to draw', () => {
    seriesQuery = { data: undefined, error: new Error('API error: 503') }
    burnDownQuery = { data: undefined, error: new Error('API error: 503') }
    renderPage()
    // The burn-down, SLI, burn rate and errors charts
    expect(screen.getAllByText(/Couldn't load this chart/)).toHaveLength(4)
    expect(screen.getAllByRole('button', { name: 'Try again' })).toHaveLength(4)
  })

  it('has no burn sections for a latency SLO', () => {
    withBudget({ budget_remaining: 0.9, burn_rate: 0.91, p99_ms: 659, status: 'healthy' }, { ...checkout, slo_type: 'latency', target: 725 })
    renderPage()
    expect(screen.queryByRole('heading', { name: 'Error budget left' })).not.toBeInTheDocument()
    expect(screen.queryByRole('heading', { name: 'Burn rate' })).not.toBeInTheDocument()
    expect(screen.queryByRole('heading', { name: 'Burn-rate alerts' })).not.toBeInTheDocument()
    expect(screen.queryByText(/burn-down/)).not.toBeInTheDocument()
  })

  describe('burn-rate alerts', () => {
    const budget = { budget_remaining: 0.7, burn_rate: 0.4, sli: 0.99, status: 'healthy' as const }

    it('shows both medium rows, one per long window', () => {
      withBudget({
        ...budget,
        burn_windows: [
          row({ severity: 'medium', long_window_hours: 24, short_window_minutes: 120, threshold: 3, budget_consumed_pct: 10 }),
          row({ severity: 'medium', long_window_hours: 72, short_window_minutes: 360, threshold: 1, budget_consumed_pct: 10 }),
        ],
      })
      renderPage()
      expect(burnCells('24 h')[1]).toHaveTextContent('24 h · 0.31×')
      expect(burnCells('24 h')[2]).toHaveTextContent('2 h · 0.2×')
      expect(burnCells('72 h')[3]).toHaveTextContent('1×')
      expect(burnCells('72 h')[4]).toHaveTextContent('10%')
    })

    it('reds the rates on a firing row, with the threshold as served', () => {
      withBudget({ ...budget, burn_windows: [row({ long_burn_rate: 20, short_burn_rate: 30, firing: true })] })
      renderPage()
      const cells = burnCells('1 h')
      expect(cells[3]).toHaveTextContent('14.4×')
      expect(cells[5]).toHaveTextContent('Firing')
      expect(within(cells[1]!).getByText('20×')).toHaveClass('text-bad-text')
    })

    it('does not colour a rate over its threshold on a row that cannot fire', () => {
      withBudget({ ...budget, burn_windows: [row({ long_burn_rate: 20, short_burn_rate: 30, enough_traffic: false })] })
      renderPage()
      const cells = burnCells('1 h')
      expect(within(cells[1]!).getByText('20×')).not.toHaveClass('text-bad-text')
      expect(cells[5]).toHaveTextContent('Too few failures')
      expect(cells[5]).not.toHaveTextContent('Firing')
    })

    it('reads a row short of history as that, never as healthy', () => {
      withBudget({ ...budget, burn_windows: [row({ covered: false })] })
      renderPage()
      expect(burnCells('1 h')[5]).toHaveTextContent('Not enough history')
    })

    it('fires on the fastest row with its window not yet held', () => {
      withBudget({ ...budget, burn_windows: [row({ covered: false, firing: true, long_burn_rate: 50, short_burn_rate: 50 })] })
      renderPage()
      expect(burnCells('1 h')[5]).toHaveTextContent('Firing')
    })

    it('shows a null rate as No data', () => {
      withBudget({ ...budget, burn_windows: [row({ long_burn_rate: null, short_burn_rate: null })] })
      renderPage()
      const cells = burnCells('1 h')
      expect(cells[1]).toHaveTextContent('1 h · No data')
      expect(cells[5]).toHaveTextContent('No data')
    })

    it('says when the rows come, before the next agent run', () => {
      withBudget({ ...budget, burn_windows: null })
      renderPage()
      expect(screen.getByText("The burn rates appear after the SLO agent's next run.")).toBeInTheDocument()
    })

    it('says there is nothing to show without a budget', () => {
      withBudget(null)
      renderPage()
      expect(screen.getByText('Nothing measured, so there are no burn rates to show.')).toBeInTheDocument()
    })
  })

  describe('corrections', () => {
    const window = (startH: number, endH: number): CorrectionWindowInfo => ({
      id: `c${startH}`,
      slo_id: 'slo-1',
      start: new Date(NOW - startH * H).toISOString(),
      end: new Date(NOW - endH * H).toISOString(),
      reason: 'load test',
      created_by: 'admin',
      created_at: new Date(NOW).toISOString(),
    })

    it('says a correction in view is out of the budget and still in the charts', () => {
      corrections = [window(5, 3)]
      renderPage()
      expect(screen.getByText(/^The correction from .* is left out of the budget and burn-rate alerts\./)).toBeInTheDocument()
    })

    it('says nothing about a correction outside the range', () => {
      corrections = [window(50, 48)]
      renderPage({ url: '/slos/slo-1?from=now-6h&to=now' })
      expect(screen.queryByText(/left out of the budget/)).not.toBeInTheDocument()
    })
  })

  it('opens at the SLO window, and the status bar zooms the range', async () => {
    renderPage()
    expect(screen.getByText('Status · Last 30 days')).toBeInTheDocument()
    const bar = screen.getByRole('group', { name: 'POST /checkout availability status, Last 30 days' })
    const cells = within(bar).getAllByRole('button')
    expect(cells).toHaveLength(60)
    await userEvent.click(cells[59]!)
    const search = new URLSearchParams(screen.getByTestId('search').textContent ?? '')
    expect(search.get('from')).toMatch(/^\d{4}-\d{2}-\d{2}T/)
    expect(search.get('to')).toMatch(/^\d{4}-\d{2}-\d{2}T/)
  })

  it('follows a range in the URL', () => {
    renderPage({ url: '/slos/slo-1?from=now-6h&to=now' })
    expect(screen.getByText('Status · Last 6 hours')).toBeInTheDocument()
  })

  it('shows a latency SLO as p99 against its target, with no budget', () => {
    history.segments = [
      { start: new Date(NOW - 10 * H).toISOString(), end: new Date(NOW - 8 * H).toISOString(), status: 'at_risk', avg_sli: 800 },
      { start: new Date(NOW - 8 * H).toISOString(), end: new Date(NOW).toISOString(), status: 'healthy', avg_sli: 600 },
    ]
    withBudget({ budget_remaining: 0.9, burn_rate: 0.91, p99_ms: 659, status: 'healthy' }, { ...checkout, slo_type: 'latency', target: 725 })
    renderPage()
    expect(screen.getByRole('heading', { level: 1, name: 'POST /checkout latency' })).toBeInTheDocument()
    expect(screen.getByText('659 ms')).toBeInTheDocument()
    expect(screen.getByText('Within target · 66 ms to spare')).toBeInTheDocument()
    expect(screen.getByText('of 10 h')).toBeInTheDocument()
    // Three real cells: no placeholder for what latency SLOs don't measure yet
    expect(screen.queryByText(/not for latency/i)).not.toBeInTheDocument()
    const row = screen.getByRole('region', { name: 'Answer' }).firstElementChild as HTMLElement
    expect(row.style.getPropertyValue('--metric-cols')).toBe('3')
  })

  it('saves a new availability target as a fraction, with a default reason', async () => {
    renderPage()
    await userEvent.click(screen.getByRole('button', { name: 'Modify target' }))
    const dialog = screen.getByRole('dialog', { name: 'Modify target' })
    const field = within(dialog).getByLabelText('New availability target')
    expect(field).toHaveValue('97.89')
    await userEvent.clear(field)
    await userEvent.type(field, '0.99')
    expect(within(dialog).getByRole('alert')).toHaveTextContent('That looks like a fraction.')
    expect(within(dialog).getByRole('button', { name: 'Save target' })).toBeDisabled()
    await userEvent.clear(field)
    await userEvent.type(field, '99.5')
    expect(within(dialog).getByText(/99\.50% allows 0\.5% of requests to fail: about 4 h of full outage in 30 days\./)).toBeInTheDocument()
    await userEvent.click(within(dialog).getByRole('button', { name: 'Save target' }))
    expect(mutate).toHaveBeenCalledWith(
      { sloId: 'slo-1', body: { target: 0.995, reason: 'Changed on the SLO page' } },
      expect.anything(),
    )
  })

  it('explains to a viewer instead of opening Modify target', async () => {
    renderPage({ role: 'viewer' })
    await userEvent.click(screen.getByRole('button', { name: 'Modify target' }))
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(screen.getByRole('status')).toHaveTextContent("Modify target isn't available.")
  })

  it('says when an SLO is not found, and when it could not load', () => {
    budgetResult = { isLoading: false, isError: true, error: new Error('SLO slo-9 not found'), refetch: vi.fn() }
    const { unmount } = renderPage()
    expect(screen.getByText('SLO not found')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'All SLOs' })).toHaveAttribute('href', '/slos')
    unmount()
    budgetResult = { isLoading: false, isError: true, error: new Error('API error: 503'), refetch: vi.fn() }
    renderPage()
    expect(screen.getByText("Couldn't load this SLO")).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument()
  })

  it('keeps the page when a refresh fails with the SLO still held', () => {
    budgetResult = { ...budgetResult, isError: true, error: new Error('API error: 503') }
    renderPage()
    expect(screen.queryByText("Couldn't load this SLO")).not.toBeInTheDocument()
    expect(screen.getByRole('heading', { name: 'Error budget left' })).toBeInTheDocument()
  })

  it('says not found when a refresh finds the SLO deleted, not the old page', () => {
    budgetResult = { ...budgetResult, isError: true, error: new Error('SLO slo-1 not found') }
    renderPage()
    expect(screen.getByText('SLO not found')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'All SLOs' })).toHaveAttribute('href', '/slos')
    expect(screen.queryByRole('heading', { name: 'Error budget left' })).not.toBeInTheDocument()
  })

  it('keeps the status bar when its refresh fails, and offers a retry when its first load does', () => {
    historyQuery = { isError: true }
    const { unmount } = renderPage()
    expect(screen.queryByText(/Couldn't load the status history/)).not.toBeInTheDocument()
    expect(screen.getByRole('group', { name: /^POST \/checkout availability status, / })).toBeInTheDocument()
    unmount()
    historyQuery = { data: undefined, isError: true }
    renderPage()
    expect(screen.getByText(/Couldn't load the status history/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Try again' })).toBeInTheDocument()
  })

  describe('removing it', () => {
    const openFromMenu = async () => {
      await userEvent.click(screen.getByRole('button', { name: 'More actions' }))
      await userEvent.click(await screen.findByRole('menuitem', { name: 'Remove SLO' }))
      return screen.findByRole('alertdialog', { name: 'Remove this SLO?' })
    }

    it('names the SLO and what happens next, with Keep focused first, and Keep does nothing', async () => {
      const remove = vi.spyOn(api, 'removeSlo')
      renderPage()
      const dialog = await openFromMenu()
      expect(dialog).toHaveTextContent('POST /checkout availability · checkout')
      expect(dialog).toHaveTextContent('97.89% availability')
      expect(dialog).toHaveTextContent("AgentTel stops measuring it and it leaves your lists. Its history stays in the audit log and past reports. The SLO agent won't propose it again, but you can add it back by hand.")
      expect(dialog).not.toHaveTextContent('freeze')
      const keep = within(dialog).getByRole('button', { name: 'Keep' })
      expect(keep).toHaveFocus()
      await userEvent.click(keep)
      expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
      await waitFor(() => expect(screen.getByRole('button', { name: 'More actions' })).toHaveFocus())
      expect(remove).not.toHaveBeenCalled()
    })

    it('closes on Escape, and a click outside does not choose', async () => {
      renderPage()
      const dialog = await openFromMenu()
      fireEvent.pointerDown(document.body)
      expect(dialog).toBeInTheDocument()
      await userEvent.keyboard('{Escape}')
      expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
    })

    it('says a recorded freeze stays', async () => {
      // Beside the budget, as the route serves it
      budgetResult = { data: { slo: checkout, budget: { budget_remaining: 0, burn_rate: 3, sli: 0.9, status: 'breached' }, service_frozen: true }, isLoading: false, isError: false, refetch: vi.fn() }
      renderPage()
      expect(await openFromMenu()).toHaveTextContent(
        "checkout has a freeze recorded. Removing this SLO doesn't lift it. You can lift it on the Error Budget agent page.",
      )
    })

    it('removes it, then goes back to the list and says so', async () => {
      const remove = vi.spyOn(api, 'removeSlo').mockResolvedValue({ id: 'slo-1', removed_at: new Date(NOW).toISOString(), removed_by: 'alice' })
      renderPage()
      const dialog = await openFromMenu()
      await userEvent.click(within(dialog).getByRole('button', { name: 'Remove SLO' }))
      expect(remove).toHaveBeenCalledWith('slo-1')
      await waitFor(() => expect(toastDone).toHaveBeenCalledWith('SLO removed'))
      expect(await screen.findByText('The SLO list')).toBeInTheDocument()
    })

    it('keeps the dialog and says why when the removal fails', async () => {
      vi.spyOn(api, 'removeSlo').mockRejectedValue(new Error('API error: 503'))
      renderPage()
      const dialog = await openFromMenu()
      await userEvent.click(within(dialog).getByRole('button', { name: 'Remove SLO' }))
      await waitFor(() => expect(toastFailed).toHaveBeenCalledWith("Couldn't remove the SLO", 'API error: 503'))
      expect(screen.getByRole('alertdialog')).toBeInTheDocument()
    })

    it('explains to a viewer, from the menu and the No data card, and opens nothing', async () => {
      const remove = vi.spyOn(api, 'removeSlo')
      withBudget({ budget_remaining: 1, burn_rate: null, status: 'no_data' })
      renderPage({ role: 'viewer' })
      await userEvent.click(screen.getByRole('button', { name: 'More actions' }))
      await userEvent.click(await screen.findByRole('menuitem', { name: 'Remove SLO' }))
      expect(await screen.findByRole('status')).toHaveTextContent("Remove SLO isn't available.")
      expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
      await userEvent.keyboard('{Escape}{Escape}')
      await userEvent.click(screen.getByRole('button', { name: 'Remove SLO' }))
      expect(await screen.findByRole('status')).toHaveTextContent("Remove SLO isn't available.")
      expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
      expect(remove).not.toHaveBeenCalled()
    })

    it('offers it on the No data card, in the words that say why', async () => {
      withBudget({ budget_remaining: 1, burn_rate: null, status: 'no_data' })
      renderPage()
      expect(screen.getByText(/If the route was renamed, remove this SLO: the SLO agent proposes one for the new route once it sees traffic\./)).toBeInTheDocument()
      const button = screen.getByRole('button', { name: 'Remove SLO' })
      await userEvent.click(button)
      const dialog = await screen.findByRole('alertdialog')
      await userEvent.click(within(dialog).getByRole('button', { name: 'Keep' }))
      await waitFor(() => expect(button).toHaveFocus())
    })

    it('says an old link was removed, by whom and when, with the audit log', () => {
      budgetResult = {
        isLoading: false,
        isError: true,
        refetch: vi.fn(),
        error: new ResponseError(404, 'SLO checkout-availability was removed', {
          removed_at: new Date(NOW - 2 * H).toISOString(),
          removed_by: 'alice',
          name: 'checkout-availability',
          statement: '97.89% availability',
        }),
      }
      renderPage()
      expect(screen.getByText('This SLO was removed')).toBeInTheDocument()
      expect(screen.getByText('checkout-availability')).toBeInTheDocument()
      expect(screen.getByText('97.89% availability')).toBeInTheDocument()
      expect(screen.getByText(/^Removed by alice /)).toBeInTheDocument()
      expect(screen.getByRole('link', { name: 'Open the audit log' }).getAttribute('href')).toMatch(/^\/settings\/audit\?routine=1&from=/)
      expect(screen.queryByText("Couldn't load this SLO")).not.toBeInTheDocument()
    })

    it('reads the same on a page left open when someone else removes it', () => {
      budgetResult = {
        ...budgetResult,
        isError: true,
        error: new ResponseError(404, 'SLO x was removed', { removed_at: new Date(NOW).toISOString(), removed_by: 'alice', name: 'x', statement: '99%' }),
      }
      renderPage()
      expect(screen.getByText('This SLO was removed')).toBeInTheDocument()
      expect(screen.queryByRole('heading', { name: 'Error budget left' })).not.toBeInTheDocument()
    })

    it('keeps "SLO not found" for an unknown id', () => {
      budgetResult = { isLoading: false, isError: true, refetch: vi.fn(), error: new ResponseError(404, 'SLO nope not found', { detail: 'SLO nope not found' }) }
      renderPage()
      expect(screen.getByText('SLO not found')).toBeInTheDocument()
    })
  })

  it('shows a loading state, not an empty page', () => {
    budgetResult = { isLoading: true, isError: false, refetch: vi.fn() }
    renderPage()
    expect(screen.getByLabelText('Loading the SLO')).toHaveAttribute('aria-busy', 'true')
  })
})
