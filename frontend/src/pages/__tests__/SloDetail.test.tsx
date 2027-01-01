import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom'
import { api, ResponseError, type BurnWindow, type CorrectionWindowInfo, type SloAgentInsights, type SloBudgetInfo, type SloInfo, type SloPreview, type SloRules, type SloSeries, type StatusHistoryResponse, type TargetRecommendation } from '@/api/client'
import { TimeRangeProvider } from '@/contexts/TimeRangeContext'
import { formatAt, formatAtSpan } from '@/lib/format'
import { rangeLabel, toParam } from '@/lib/time-range'
import { WriteAccessProvider } from '@/ui'
import { TimeControl } from '@/ui/TimeControl'

// The SLO page: the answer row from the API's status, the status bar and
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
  objective: 0.9789,
  threshold_ms: null,
  statement: '97.89% availability',
  statement_short: '97.89%',
  bad_noun: 'failed requests',
  window_days: 30,
  created_by: 'slo-agent',
}

const latencySlo: SloInfo = {
  ...checkout,
  name: 'checkout-latency',
  slo_type: 'latency',
  target: 300,
  objective: 0.99,
  threshold_ms: 300,
  statement: '99% of requests under 300 ms',
  statement_short: '99% under 300 ms',
  bad_noun: 'slow requests',
}

const RULES: SloRules = {
  window_days: [7, 28, 30, 90],
  availability_target: { min: 0.9, max: 0.99999 },
  latency_threshold_min_ms: 0.001,
  latency_objective: { min: 0.9, max: 0.999, default: 0.99 },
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
// What GET /api/agents/slo-agent/insights answers: the SLO agent's suggestions, and its params
let recommendations: TargetRecommendation[]
let agentParams: Record<string, string | number | boolean>

vi.mock('@/hooks/useSlos', () => ({
  useSloBudget: () => budgetResult,
  useSloStatusHistory: () => ({ data: history, isLoading: false, isError: false, refetch: vi.fn() }),
  useSloStatusHistoryInRange: (_id: string, range: unknown) => {
    historyRange(range)
    return { data: history, isLoading: false, isError: false, refetch: vi.fn(), ...historyQuery }
  },
  useSloSeries: () => ({ data: series, isLoading: false, error: null, errorUpdatedAt: 0, refetch: vi.fn(), ...seriesQuery }),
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
    errorUpdatedAt: 0,
    refetch: vi.fn(),
    ...burnDownQuery,
  }),
}))
const addCorrection = vi.fn()
const removeCorrection = vi.fn()
const resetAdd = vi.fn()
let addError: Error | null
vi.mock('@/hooks/useSloAgent', () => ({
  useEditSloTarget: () => ({ mutate, isPending: false }),
  useSloCorrectionWindows: () => ({ data: corrections }),
  useCreateCorrectionWindow: () => ({ mutate: addCorrection, isPending: false, error: addError, reset: resetAdd }),
  useRemoveCorrectionWindow: () => ({ mutate: removeCorrection, isPending: false }),
}))
let previewAnswer: SloPreview | null
const previewAsked = vi.fn()
vi.mock('@/components/slo/sloForm', async importOriginal => ({
  ...(await importOriginal<typeof import('@/components/slo/sloForm')>()),
  useSloRules: () => RULES,
  useSloPreview: (body: unknown) => {
    previewAsked(body)
    return previewAnswer
  },
}))
const { toastDone, toastFailed } = vi.hoisted(() => ({ toastDone: vi.fn(), toastFailed: vi.fn() }))
vi.mock('@/ui/toast', async importOriginal => ({ ...(await importOriginal<typeof import('@/ui/toast')>()), toastDone, toastFailed }))
vi.mock('@/hooks/useDeployments', () => ({ useDeployments: () => ({ data: [] }) }))
vi.mock('@/contexts/ThemeContext', () => ({ useTheme: () => ({ resolvedTheme: 'light' }) }))
// Each chart's option, as the page hands it to ECharts: nothing is drawn
const { drawn } = vi.hoisted(() => ({ drawn: [] as unknown[] }))
vi.mock('echarts-for-react/lib/core', () => ({
  default: ({ option }: { option?: unknown }) => {
    drawn.push(option)
    return null
  },
}))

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
  const rendered = render(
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
  return { ...rendered, client }
}

beforeEach(() => {
  vi.restoreAllMocks()
  drawn.length = 0
  recommendations = []
  agentParams = {}
  vi.spyOn(api, 'getAgentInsights').mockImplementation(async () => ({ agent: { config: { params: agentParams } }, recommendations }) as unknown as SloAgentInsights)
  toastDone.mockClear()
  toastFailed.mockClear()
  mutate.mockClear()
  historyRange.mockClear()
  previewAsked.mockClear()
  previewAnswer = null
  corrections = []
  addCorrection.mockClear()
  removeCorrection.mockClear()
  addError = null
  seriesQuery = {}
  burnDownQuery = {}
  historyQuery = {}
  series = {
    slo_id: 'slo-1',
    from: new Date(NOW - 30 * 24 * H).toISOString(),
    to: new Date(NOW).toISOString(),
    step_seconds: 21_600,
    as_of: new Date(NOW).toISOString(),
    resolution_seconds: 3600,
    settle_seconds: 300,
    slo_updated_at: null,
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

  it("says too few requests to measure when GET budget gives no budget and that reason beside it", () => {
    // The API's real shape: budget null while has_data is false, and why at the top of the answer
    budgetResult = { data: { slo: checkout, budget: null, status_reason: 'too_few_requests' }, isLoading: false, isError: false, refetch: vi.fn() }
    renderPage()
    const answer = screen.getByRole('region', { name: 'Answer' })
    // The Status metric's detail, and the card under it heads with the same words
    expect(within(answer).getByText('Too few requests in 30 days to measure')).toBeInTheDocument()
    expect(screen.getAllByText('Too few requests in 30 days to measure')).toHaveLength(2)
    expect(
      within(answer).getByText('No data: POST /checkout had too few requests in the last 30 days to measure, so nothing can alert yet.'),
    ).toBeInTheDocument()
    // The SLI metric, and the last hour's burn: some of those few requests may be in it
    expect(within(answer).getByText('Too few requests')).toBeInTheDocument()
    expect(within(answer).getByText('Too few requests to measure')).toBeInTheDocument()
    expect(within(answer).queryByText('No requests in the last hour')).not.toBeInTheDocument()
    expect(
      screen.getByText('POST /checkout on checkout had too few requests in the SLO window to measure, so nothing alerts yet.'),
    ).toBeInTheDocument()
    expect(screen.queryByText(/If the route was renamed/)).not.toBeInTheDocument()
    expect(screen.queryByText(/^Nothing called/)).not.toBeInTheDocument()
    expect(screen.queryByText(/No requests in 30 days/)).not.toBeInTheDocument()
    expect(within(answer).queryByText(/100(\.0)?%/)).not.toBeInTheDocument()
  })

  it("shows its stopped-serving words from the reason beside a null budget, as GET budget gives it", () => {
    budgetResult = { data: { slo: checkout, budget: null, status_reason: 'stopped_serving' }, isLoading: false, isError: false, refetch: vi.fn() }
    renderPage()
    expect(screen.getAllByText('No requests served in 30 days')).toHaveLength(2)
    expect(screen.queryByText(/^Nothing called/)).not.toBeInTheDocument()
  })

  it('says an operation that stopped serving served no requests, and that its outgoing calls are not counted', () => {
    // The charts still show its outgoing calls, so "nothing called it" would read wrong beside them
    withBudget({ budget_remaining: 1, burn_rate: null, sli: null, status: 'no_data', status_reason: 'stopped_serving' })
    renderPage()
    const answer = screen.getByRole('region', { name: 'Answer' })
    expect(within(answer).getByText('No requests served in 30 days')).toBeInTheDocument()
    expect(
      within(answer).getByText(
        "No data: POST /checkout served no requests in the last 30 days, so there is nothing to measure and nothing can alert. The charts still show its outgoing calls, which aren't counted for an operation that serves requests.",
      ),
    ).toBeInTheDocument()
    expect(within(answer).queryByText(/No requests in 30 days/)).not.toBeInTheDocument()
    expect(within(answer).queryByText(/100(\.0)?%/)).not.toBeInTheDocument()
    // The card under it heads with the same words
    expect(screen.getAllByText('No requests served in 30 days')).toHaveLength(2)
    expect(screen.queryByText('No requests in 30 days')).not.toBeInTheDocument()
  })

  it("says in the card that an operation that stopped serving served no requests, not that nothing called it", () => {
    withBudget({ budget_remaining: 1, burn_rate: null, sli: null, status: 'no_data', status_reason: 'stopped_serving' })
    renderPage()
    expect(
      screen.getByText(
        'POST /checkout on checkout served no requests in the SLO window, so there is nothing to measure and nothing alerts. ' +
          'If the route was renamed, remove this SLO: the SLO agent proposes one for the new route once it sees traffic.',
      ),
    ).toBeInTheDocument()
    expect(screen.queryByText(/^Nothing called/)).not.toBeInTheDocument()
    // The outgoing calls are said once, in the why line
    expect(screen.getAllByText(/outgoing calls/)).toHaveLength(1)
  })

  it.each([
    ['stopped_serving', 'checkout served no requests in the SLO window, so there is nothing to measure and nothing alerts. '],
    ['no_requests', 'Nothing called checkout in the SLO window, so there is nothing to measure and nothing alerts. '],
  ])('names a whole service once in the card (%s)', (reason, said) => {
    withBudget({ budget_remaining: 1, burn_rate: null, sli: null, status: 'no_data', status_reason: reason }, { ...checkout, operation_name: null })
    renderPage()
    expect(
      screen.getByText(`${said}If the route was renamed, remove this SLO: the SLO agent proposes one for the new route once it sees traffic.`),
    ).toBeInTheDocument()
    expect(screen.queryByText(/checkout on checkout/)).not.toBeInTheDocument()
  })

  it('keeps the card saying nothing called it when nothing did', () => {
    withBudget({ budget_remaining: 1, burn_rate: null, sli: null, status: 'no_data', status_reason: 'no_requests' })
    renderPage()
    expect(
      screen.getByText(
        'Nothing called POST /checkout on checkout in the SLO window, so there is nothing to measure and nothing alerts. ' +
          'If the route was renamed, remove this SLO: the SLO agent proposes one for the new route once it sees traffic.',
      ),
    ).toBeInTheDocument()
  })

  it('says it served no requests in its SLI and burn cells too, not that it had none', () => {
    // Its outgoing calls go on in the window and the last hour, and its charts show them
    withBudget({ budget_remaining: 1, burn_rate: null, sli: null, status: 'no_data', status_reason: 'stopped_serving' })
    renderPage()
    const answer = screen.getByRole('region', { name: 'Answer' })
    expect(within(answer).getByText('No requests served')).toBeInTheDocument()
    expect(within(answer).getByText('No requests served in the last hour')).toBeInTheDocument()
    expect(within(answer).queryByText('No requests')).not.toBeInTheDocument()
    expect(within(answer).queryByText('No requests in the last hour')).not.toBeInTheDocument()
  })

  it('keeps "No requests" in those cells when nothing called it', () => {
    withBudget({ budget_remaining: 1, burn_rate: null, sli: null, status: 'no_data', status_reason: 'no_requests' })
    renderPage()
    const answer = screen.getByRole('region', { name: 'Answer' })
    expect(within(answer).getByText('No requests')).toBeInTheDocument()
    expect(within(answer).getByText('No requests in the last hour')).toBeInTheDocument()
    expect(within(answer).queryByText(/served/)).not.toBeInTheDocument()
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
    expect(within(answer).getByText('Runs out: already spent')).toBeInTheDocument()
    expect(within(answer).getByText('Over 3 h so far')).toBeInTheDocument()
    expect(within(answer).queryByText('Under target')).not.toBeInTheDocument()
    expect(within(answer).queryByText('Runs out: too early to say')).not.toBeInTheDocument()
    expect(within(answer).getByText(/^Measured over the last 3 h · budget warnings start /)).toBeInTheDocument()
    // No budget tone: the figure reads in plain text, as there are no zones while warming up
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

  // With no range picked for the page, an SLO with less history than Last 24 hours
  // opens on the shortest preset that holds all of it: Last 1 hour, Last 6 hours, then Last 24 hours. Its history is
  // its budget's covered_from to now. A picked range always stays: the time control's, a link's, the drill-down's
  describe('the range it opens on', () => {
    const MIN = 60_000
    // The clock stands still at NOW, so a history of exactly 1 h is exactly that
    beforeEach(() => vi.useFakeTimers({ toFake: ['Date'], now: NOW }))
    afterEach(() => vi.useRealTimers())

    /** An SLO whose history began `held` ms before NOW, warming up as one under a day old does. */
    const newSlo = (held: number, over: Partial<NonNullable<SloBudgetInfo['budget']>> = {}, slo: SloInfo = checkout) =>
      withBudget({
        budget_remaining: 0.96,
        burn_rate: 0.09,
        sli: 0.9975,
        status: 'warming_up',
        status_reason: 'warming_up',
        warming_up: true,
        warming_up_until: new Date(NOW - held + 24 * H).toISOString(),
        covered_from: new Date(NOW - held).toISOString(),
        ...over,
      }, slo)
    const warmedUp = { status: 'healthy', status_reason: 'within_target', warming_up: false, warming_up_until: null } as const
    /** Every range the page has read its status over, from its first draw on: the ones it drew. */
    const ranges = () => new Set(historyRange.mock.calls.map(([r]) => (r as { from: string }).from))
    const statusHeading = () => screen.getByRole('heading', { name: /^Status · / })

    it.each([
      ['22 minutes', 22 * MIN, 'now-1h', 'Last 1 hour'],
      ['exactly 1 hour', H, 'now-1h', 'Last 1 hour'],
      ['just over 1 hour', H + 1000, 'now-6h', 'Last 6 hours'],
      ['exactly 6 hours', 6 * H, 'now-6h', 'Last 6 hours'],
      ['just over 6 hours', 6 * H + 1000, 'now-24h', 'Last 24 hours'],
      ['just under 24 hours', 24 * H - 1000, 'now-24h', 'Last 24 hours'],
    ])('with %s of history, opens on the shortest preset that holds it all', (_, held, from, label) => {
      newSlo(held)
      renderPage()
      expect(screen.getByText(label)).toBeInTheDocument()
      expect(statusHeading()).toHaveTextContent(`Status · ${label}`)
      // From its first draw: never drawn at Last 24 hours, then moved
      expect(ranges()).toEqual(new Set([from]))
      expect(screen.getByTestId('search')).toBeEmptyDOMElement()
    })

    it.each([
      ['still warming up', {}, 'now-24h', 'Last 24 hours'],
      ['warmed up', warmedUp, 'now-30d', 'Last 30 days'],
    ])('with exactly 24 hours of history, %s, opens as an older SLO does', (_, over, from, label) => {
      newSlo(24 * H, over)
      renderPage()
      expect(screen.getByText(label)).toBeInTheDocument()
      expect(ranges()).toEqual(new Set([from]))
    })

    it('goes by its history, not by whether it is warming up', () => {
      newSlo(3 * H, warmedUp)
      renderPage()
      expect(screen.getByText('Last 6 hours')).toBeInTheDocument()
      expect(ranges()).toEqual(new Set(['now-6h']))
    })

    // Its warm-up isn't timed from where its data starts: on a store that holds under a day, it starts at the later of
    // its service's first sighting and the store's start, which can be hours before its own first request. The range
    // holds its data, from covered_from, whichever of the two starts first
    it.each([
      ['its warm-up began hours before its data', 40 * MIN, NOW + 19 * H, 'now-1h', 'Last 1 hour'],
      ['its warm-up began after its data', 5 * H, NOW + 23 * H + 30 * MIN, 'now-6h', 'Last 6 hours'],
    ])('goes by where its data starts, not by its warm-up: %s', (_, held, until, from, label) => {
      newSlo(held, { warming_up_until: new Date(until).toISOString() })
      renderPage()
      expect(screen.getByText(label)).toBeInTheDocument()
      expect(statusHeading()).toHaveTextContent(`Status · ${label}`)
      expect(ranges()).toEqual(new Set([from]))
    })

    /** The page under the top bar's time control, with the browser's Back and Forward, and a way to another SLO's page. */
    function renderWithTimeControl(entries: string[] = ['/slos/slo-1']) {
      const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
      function Steps() {
        const navigate = useNavigate()
        return (
          <>
            <button type="button" onClick={() => navigate(-1)}>Browser back</button>
            <button type="button" onClick={() => navigate(1)}>Browser forward</button>
            <button type="button" onClick={() => navigate('/slos/slo-2')}>Another SLO</button>
          </>
        )
      }
      const tree = () => (
        <QueryClientProvider client={client}>
          <WriteAccessProvider readOnlyDemo={false} role="operator">
            <MemoryRouter initialEntries={entries} initialIndex={entries.length - 1}>
              <TimeRangeProvider>
                <TimeControl />
                <Steps />
                <Routes>
                  <Route path="/slos/:sloId" element={<><SloDetail /><Where /></>} />
                </Routes>
              </TimeRangeProvider>
            </MemoryRouter>
          </WriteAccessProvider>
        </QueryClientProvider>
      )
      const rendered = render(tree())
      // The budget read again (its 30 s refetch): the page draws again with the clock as it is then
      return { ...rendered, readAgain: () => rendered.rerender(tree()) }
    }
    const control = () => screen.getByRole('button', { name: /^Time range: / })
    // Clicks fired, not a user's whole pointer sequence: these draw the page many times, and must stay quick on a busy machine
    const back = () => fireEvent.click(screen.getByRole('button', { name: 'Browser back' }))
    const forward = () => fireEvent.click(screen.getByRole('button', { name: 'Browser forward' }))
    const pick = (preset: string) => {
      fireEvent.click(control())
      fireEvent.click(within(screen.getByRole('group', { name: 'Presets' })).getByRole('button', { name: preset }))
    }

    it('keeps the range it opened on while the page is open, as its history grows past it', () => {
      newSlo(50 * MIN)
      const { readAgain } = renderWithTimeControl()
      expect(control()).toHaveAccessibleName('Time range: Last 1 hour, live')
      // 20 minutes on, the budget read again: 70 minutes of history, and the page stays where it opened
      vi.setSystemTime(NOW + 20 * MIN)
      readAgain()
      expect(control()).toHaveAccessibleName('Time range: Last 1 hour, live')
      expect(statusHeading()).toHaveTextContent('Status · Last 1 hour')
      expect(ranges()).toEqual(new Set(['now-1h']))
      expect(screen.getByTestId('search')).toBeEmptyDOMElement()
    })

    // The page stays as the route moves from one SLO to another (the command palette, Create SLO): what it opened on
    // was the first SLO's, and the next one opens on the range that holds its own history
    it.each([
      ['its budget read after the move', true],
      ['its budget already read', false],
    ])('opens another new SLO it moves to on the range that holds that one’s history (%s)', (_, loads) => {
      const cart: SloInfo = { ...checkout, id: 'slo-2', name: 'cart-availability', service_name: 'cart', operation_name: 'POST /cart' }
      newSlo(40 * MIN)
      const { readAgain } = renderWithTimeControl()
      expect(control()).toHaveAccessibleName('Time range: Last 1 hour, live')

      historyRange.mockClear()
      if (loads) budgetResult = { isLoading: true, isError: false, refetch: vi.fn() }
      else newSlo(3 * H, {}, cart)
      fireEvent.click(screen.getByRole('button', { name: 'Another SLO' }))
      if (loads) {
        newSlo(3 * H, {}, cart)
        readAgain()
      }
      expect(control()).toHaveAccessibleName('Time range: Last 6 hours, live')
      expect(statusHeading()).toHaveTextContent('Status · Last 6 hours')
      // From its first draw: never drawn at the first SLO's range, or another, then moved
      expect(ranges()).toEqual(new Set(['now-6h']))
      expect(screen.getByTestId('search')).toBeEmptyDOMElement()
    })

    it('keeps a range picked in the time control, and Back and Forward keep each entry’s', () => {
      newSlo(40 * MIN)
      renderWithTimeControl()
      expect(control()).toHaveAccessibleName('Time range: Last 1 hour, live')

      pick('Last 24 hours')
      expect(screen.getByTestId('search')).toHaveTextContent('?from=now-24h&to=now')
      expect(control()).toHaveAccessibleName('Time range: Last 24 hours, live')
      expect(statusHeading()).toHaveTextContent('Status · Last 24 hours')

      // Back: the page as it opened, on the range it opened on; Forward: the picked one again
      back()
      expect(screen.getByTestId('search')).toBeEmptyDOMElement()
      expect(control()).toHaveAccessibleName('Time range: Last 1 hour, live')
      expect(statusHeading()).toHaveTextContent('Status · Last 1 hour')
      forward()
      expect(control()).toHaveAccessibleName('Time range: Last 24 hours, live')
    })

    it('takes the range it opened on, picked in the time control, as a pick: in the URL, it stays', () => {
      newSlo(40 * MIN)
      const { readAgain } = renderWithTimeControl()
      pick('Last 1 hour')
      expect(screen.getByTestId('search')).toHaveTextContent('?from=now-1h&to=now')
      // Hours on, the budget read again: 3 h 40 min of history no longer fits in it, and it stays
      vi.setSystemTime(NOW + 3 * H)
      readAgain()
      expect(control()).toHaveAccessibleName('Time range: Last 1 hour, live')
      expect(screen.getByTestId('search')).toHaveTextContent('?from=now-1h&to=now')
    })

    it.each([
      ['a preset', { from: 'now-7d', to: 'now' }],
      ['a fixed range', { from: toParam(new Date(NOW - 3 * H)), to: toParam(new Date(NOW - 2 * H)) }],
    ])('keeps the range a link carries (%s), and Back to the page with none opens on the range that holds its history', (_, link) => {
      newSlo(40 * MIN)
      renderWithTimeControl(['/slos/slo-1', `/slos/slo-1?${new URLSearchParams(link)}`])
      const linked = `Status · ${rangeLabel(link.from, link.to, new Date(NOW))}`
      expect(statusHeading()).toHaveTextContent(linked)
      expect(ranges()).toEqual(new Set([link.from]))
      back()
      expect(statusHeading()).toHaveTextContent('Status · Last 1 hour')
      forward()
      expect(statusHeading()).toHaveTextContent(linked)
      expect(screen.getByTestId('search')).toHaveTextContent(`?${new URLSearchParams(link)}`)
    })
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

  it('draws the charts on their buckets’ own times when the chart counts from inside the first one', () => {
    // Read at 16:38, 30 days of 6 h buckets count from 16:00, inside the bucket that starts at 12:00
    const local = (day: number, h: number, m = 0) => new Date(2026, 9, day, h, m).getTime()
    const bucket = (start: number, bad: number) => ({ start: new Date(start).toISOString(), total: 500, errors: bad, bad, sli: 1 - bad / 500, burn_rate: bad / 5, p99_ms: 120 })
    series = {
      ...series,
      from: new Date(local(13, 16)).toISOString(),
      to: new Date(local(14, 4, 38)).toISOString(),
      as_of: new Date(local(14, 4, 38)).toISOString(),
      buckets: [bucket(local(13, 12), 2), bucket(local(13, 18), 1), bucket(local(14, 0), 4)],
    }
    renderPage()
    expect(screen.getByText('6 h buckets · 7 errors in 1.5k requests · click or drag for details')).toBeInTheDocument()

    const chart = screen.getByRole('application', { name: /^Errors of/ })
    const live = () => chart.closest('figure')?.querySelector('[aria-live="polite"]')?.textContent?.replace(/\u00a0/g, ' ')
    const read = ['Home', 'ArrowRight', 'ArrowRight'].map(key => {
      fireEvent.keyDown(chart, { key })
      return live()
    })
    expect(read).toEqual(['13 Oct 12:00 – 18:00, 2 errors', '13 Oct 18:00 – 00:00, 1 error', '14 Oct 00:00 – 06:00 · in progress, 4 errors'])
  })

  it("marks where the budget turns At risk at its service's own line, and says it in the answer row", () => {
    /** The At risk lines on the charts drawn, each once: "name @ value". */
    const marks = () => [
      ...new Set(
        drawn
          .flatMap(option => (option as { series?: { markLine?: { data?: { name?: string; yAxis?: number }[] } }[] } | null)?.series ?? [])
          .flatMap(series => series.markLine?.data ?? [])
          .filter(line => line.name?.startsWith('At risk'))
          .map(line => `${line.name} @ ${line.yAxis}`),
      ),
    ]
    withBudget({ budget_remaining: 0.35, burn_rate: 0.4, sli: 0.99, status: 'at_risk', status_reason: 'low_budget', at_risk_line: 0.4 })
    const { unmount } = renderPage()
    const answer = screen.getByRole('region', { name: 'Answer' })
    expect(within(answer).getAllByText('40% or less of the budget left').length).toBeGreaterThan(0)
    expect(within(answer).getByText('At risk: 40% or less of the budget is left.')).toBeInTheDocument()
    expect(marks()).toEqual(['At risk at 40% or less @ 0.4'])
    unmount()

    // A budget measured before it kept its line: the Error Budget agent's default
    drawn.length = 0
    withBudget({ budget_remaining: 0.22, burn_rate: 0.4, sli: 0.99, status: 'at_risk', status_reason: 'low_budget' })
    const again = renderPage()
    expect(within(screen.getByRole('region', { name: 'Answer' })).getByText('At risk: 25% or less of the budget is left.')).toBeInTheDocument()
    expect(marks()).toEqual(['At risk at 25% or less @ 0.25'])
    again.unmount()

    // Warming up drives no zones, so no line marks where one turns
    drawn.length = 0
    withBudget({ budget_remaining: 0.22, burn_rate: 0.4, sli: 0.99, status: 'warming_up', status_reason: 'warming_up', warming_up: true, at_risk_line: 0.4 })
    renderPage()
    expect(drawn.length).toBeGreaterThan(0)
    expect(marks()).toEqual([])
  })

  it("labels the At risk line at its start, above it, and the budget left at the line's end, so the two never meet", () => {
    burnDownQuery = {
      data: {
        slo_id: 'slo-1', window_days: 30, step_seconds: 21_600, covered_from: null,
        points: [{ at: new Date(NOW).toISOString(), budget_remaining: 0.22, partial: false }],
      },
    }
    withBudget({ budget_remaining: 0.22, burn_rate: 0.4, sli: 0.99, status: 'at_risk', status_reason: 'low_budget', at_risk_line: 0.25 })
    renderPage()

    type Drawn = { series?: { endLabel?: { formatter?: () => string; align?: string }; markLine?: { data?: { name?: string; label?: { position?: string } }[] } }[] } | null
    const budgetChart = (drawn as Drawn[]).filter(o => o?.series?.some(s => s.markLine?.data?.some(l => l.name === 'At risk at 25% or less'))).pop()
    const [series] = budgetChart?.series ?? []
    expect(series?.endLabel?.formatter?.()).toBe('22.0%')
    expect(series?.endLabel?.align).toBe('right')
    expect(series?.markLine?.data?.find(l => l.name === 'At risk at 25% or less')?.label?.position).toBe('insideStartTop')
  })

  it(`puts the burn-down's "No data" in the half of the plot away from the At risk line, labelled at its start, when the SLO is new`, () => {
    // Five days of history in a 30-day window, on a 40% line: the line is under the plot's middle, so the top
    burnDownQuery = {
      data: {
        slo_id: 'slo-1', window_days: 30, step_seconds: 21_600, covered_from: new Date(NOW - 5 * 86_400_000).toISOString(),
        points: Array.from({ length: 21 }, (_, i) => ({ at: new Date(NOW - (20 - i) * 21_600_000).toISOString(), budget_remaining: 1 - i * 0.0315, partial: false })),
      },
    }
    withBudget({ budget_remaining: 0.37, burn_rate: 3, sli: 0.99, status: 'at_risk', status_reason: 'low_budget', at_risk_line: 0.4 })
    renderPage()

    type Drawn = { series?: { markArea?: { data?: { name?: string; label?: { show?: boolean; position?: string } }[][] }; markLine?: { data?: { name?: string; label?: { position?: string } }[] } }[] } | null
    const budgetChart = (drawn as Drawn[]).filter(o => o?.series?.some(s => s.markLine?.data?.some(l => l.name === 'At risk at 40% or less'))).pop()
    const [series] = budgetChart?.series ?? []
    expect(series?.markLine?.data?.find(l => l.name === 'At risk at 40% or less')?.label?.position).toBe('insideStartTop')
    const [gap] = series?.markArea?.data ?? []
    expect(gap?.[0]).toMatchObject({ name: 'No data', label: { show: true, position: 'insideTop' } })
  })

  it('says a chart could not load when a refresh fails with its figures drawn, as when there is nothing to draw', () => {
    seriesQuery = { error: new Error('API error: 503') }
    burnDownQuery = { error: new Error('API error: 503') }
    renderPage()
    // The burn-down, SLI, burn rate and errors charts: the failed state in place of the figures held
    expect(screen.getAllByText(/Couldn't load this chart\. API error: 503/)).toHaveLength(4)
    expect(screen.getAllByRole('button', { name: 'Try again' })).toHaveLength(4)
    expect(screen.queryByRole('img', { name: /^Error budget left of / })).not.toBeInTheDocument()
  })

  it('says a chart could not load when there is nothing to draw', () => {
    seriesQuery = { data: undefined, error: new Error('API error: 503') }
    burnDownQuery = { data: undefined, error: new Error('API error: 503') }
    renderPage()
    // The burn-down, SLI, burn rate and errors charts
    expect(screen.getAllByText(/Couldn't load this chart/)).toHaveLength(4)
    expect(screen.getAllByRole('button', { name: 'Try again' })).toHaveLength(4)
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
      expect(cells[5]).toHaveTextContent('Too few failed requests')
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

    /** "3 Nov, 02:00": a date and a clock, never "3 h ago". */
    const at = (h: number) => formatAt(new Date(NOW - h * H).toISOString())

    it('says a correction in view is out of the budget and still in the charts, by its times', () => {
      corrections = [window(5, 3)]
      renderPage()
      expect(
        screen.getByText(`The correction from ${at(5)} to ${at(3)} is left out of the budget and burn\u2011rate alerts.`, { exact: false }),
      ).toBeInTheDocument()
      expect(screen.getByRole('button', { name: 'Remove correction' })).toBeInTheDocument()
    })

    it('says nothing about a correction outside the range', () => {
      corrections = [window(50, 48)]
      renderPage({ url: '/slos/slo-1?from=now-6h&to=now' })
      expect(screen.queryByText(/left out of the budget/)).not.toBeInTheDocument()
      expect(screen.queryByRole('button', { name: 'Remove correction' })).not.toBeInTheDocument()
    })

    it('lists several, each with its reason and its own Remove', async () => {
      corrections = [window(9, 8), { ...window(5, 3), reason: 'Planned database upgrade' }]
      renderPage()
      const note = screen.getByText(/^2 corrections in this range are left out of the budget/).parentElement!
      const items = within(note).getAllByRole('listitem')
      expect(items.map(i => i.textContent)).toEqual([
        `${at(9)} to ${at(8)} · load test · Remove correction`,
        `${at(5)} to ${at(3)} · Planned database upgrade · Remove correction`,
      ])
      await userEvent.click(within(items[1]!).getByRole('button', { name: 'Remove correction' }))
      const dialog = await screen.findByRole('alertdialog', { name: 'Remove this correction?' })
      await userEvent.click(within(dialog).getByRole('button', { name: 'Remove correction' }))
      expect(removeCorrection).toHaveBeenCalledWith('c5', expect.anything())
    })

    it('asks once before removing one, with Cancel first, saying what can follow', async () => {
      corrections = [window(5, 3)]
      renderPage()
      const link = screen.getByRole('button', { name: 'Remove correction' })
      await userEvent.click(link)
      const dialog = await screen.findByRole('alertdialog', { name: 'Remove this correction?' })
      expect(dialog).toHaveTextContent(
        `${formatAtSpan(window(5, 3).start, window(5, 3).end)} goes back in the budget and burn\u2011rate alerts. If that turns the service red, the Error Budget agent can ask to freeze deployments.`,
      )
      const cancel = within(dialog).getByRole('button', { name: 'Cancel' })
      expect(cancel).toHaveFocus()
      fireEvent.pointerDown(document.body)
      expect(dialog).toBeInTheDocument()
      await userEvent.click(cancel)
      expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
      await waitFor(() => expect(link).toHaveFocus())
      expect(removeCorrection).not.toHaveBeenCalled()
    })

    it('removes it, closes when that went through, and puts focus on the menu once the link has gone', async () => {
      corrections = [window(5, 3)]
      renderPage()
      await userEvent.click(screen.getByRole('button', { name: 'Remove correction' }))
      const dialog = await screen.findByRole('alertdialog')
      await userEvent.click(within(dialog).getByRole('button', { name: 'Remove correction' }))
      expect(removeCorrection).toHaveBeenCalledWith('c5', expect.objectContaining({ onSuccess: expect.any(Function) }))
      // The list reads without it on the next render, which the answer's close brings
      corrections = []
      act(() => removeCorrection.mock.calls[0]![1].onSuccess())
      await waitFor(() => expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument())
      await waitFor(() => expect(screen.getByRole('button', { name: 'More actions' })).toHaveFocus())
    })

    it('explains to a viewer instead of asking', async () => {
      corrections = [window(5, 3)]
      renderPage({ role: 'viewer' })
      await userEvent.click(screen.getByRole('button', { name: 'Remove correction' }))
      expect(await screen.findByRole('status')).toHaveTextContent("Remove correction isn't available.")
      expect(screen.queryByRole('alertdialog')).not.toBeInTheDocument()
    })
  })

  describe('adding a correction', () => {
    const openFromMenu = async () => {
      await userEvent.click(screen.getByRole('button', { name: 'More actions' }))
      await userEvent.click(await screen.findByRole('menuitem', { name: 'Add correction' }))
      return screen.findByRole('dialog', { name: 'Add correction' })
    }

    it('sits in the menu between Open in the SLO agent and Remove SLO', async () => {
      renderPage()
      await userEvent.click(screen.getByRole('button', { name: 'More actions' }))
      const items = await screen.findAllByRole('menuitem')
      expect(items.map(i => i.textContent)).toEqual(['Copy SLO ID', 'Open in the SLO agent', 'Add correction', 'Remove SLO'])
    })

    it('says what it does for this SLO, and adds it with the times as UTC and the reason as written', async () => {
      renderPage()
      const dialog = await openFromMenu()
      expect(dialog).toHaveTextContent(
        'Leaves this time out of the budget and burn\u2011rate alerts for POST /checkout availability. The status bar and charts still show what the service did.',
      )
      expect(dialog).toHaveTextContent('At most 7 days, starting no more than 90 days ago. Your name and the reason go in the audit log.')
      await waitFor(() => expect(within(dialog).getByLabelText('Start')).toHaveFocus())
      const add = within(dialog).getByRole('button', { name: 'Add correction' })
      expect(add).toBeDisabled()
      fireEvent.change(within(dialog).getByLabelText('Start'), { target: { value: '2026-11-03T02:00' } })
      fireEvent.change(within(dialog).getByLabelText('End'), { target: { value: '2026-11-03T04:00' } })
      await userEvent.type(within(dialog).getByLabelText('Reason'), '  Planned database upgrade ')
      await userEvent.click(add)
      expect(addCorrection).toHaveBeenCalledWith(
        {
          start: new Date('2026-11-03T02:00').toISOString(),
          end: new Date('2026-11-03T04:00').toISOString(),
          reason: 'Planned database upgrade',
        },
        expect.objectContaining({ onSuccess: expect.any(Function) }),
      )
      act(() => addCorrection.mock.calls[0]![1].onSuccess())
      await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
      await waitFor(() => expect(screen.getByRole('button', { name: 'More actions' })).toHaveFocus())
    })

    it('asks for a reason of 3 characters', async () => {
      renderPage()
      const dialog = await openFromMenu()
      fireEvent.change(within(dialog).getByLabelText('Start'), { target: { value: '2026-11-03T02:00' } })
      fireEvent.change(within(dialog).getByLabelText('End'), { target: { value: '2026-11-03T04:00' } })
      await userEvent.type(within(dialog).getByLabelText('Reason'), 'db')
      expect(dialog).toHaveTextContent('Write at least 3 characters.')
      expect(within(dialog).getByRole('button', { name: 'Add correction' })).toBeDisabled()
    })

    it.each([
      'This overlaps a correction already on this SLO.',
      'A correction can be at most 7 days long.',
      "A correction can't start more than 90 days ago.",
      'The end must be after the start.',
    ])('shows the route refusing it in its own words: %s', async detail => {
      addError = new ResponseError(422, detail)
      renderPage()
      const dialog = await openFromMenu()
      expect(within(dialog).getByRole('alert')).toHaveTextContent(new RegExp(`^${detail.replace(/[.]/g, '\\.')}$`))
    })

    it('explains to a viewer instead of opening', async () => {
      renderPage({ role: 'viewer' })
      await userEvent.click(screen.getByRole('button', { name: 'More actions' }))
      await userEvent.click(await screen.findByRole('menuitem', { name: 'Add correction' }))
      expect(await screen.findByRole('status')).toHaveTextContent("Add correction isn't available.")
      expect(screen.queryByRole('dialog', { name: 'Add correction' })).not.toBeInTheDocument()
    })

    it("explains that an SLO with no operation can't take one", async () => {
      const wide: SloInfo = { ...latencySlo, operation_name: null, name: 'checkout latency', unmeasurable_reason: 'needs_operation' }
      withBudget({ budget_remaining: 1, burn_rate: null, status: 'no_data', status_reason: 'needs_operation' }, wide)
      renderPage()
      await userEvent.click(screen.getByRole('button', { name: 'More actions' }))
      await userEvent.click(await screen.findByRole('menuitem', { name: 'Add correction' }))
      expect(await screen.findByRole('status')).toHaveTextContent("Add correction isn't available. This SLO needs an operation.")
      expect(screen.queryByRole('dialog', { name: 'Add correction' })).not.toBeInTheDocument()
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

  describe('a latency SLO', () => {
    const measured = {
      budget_remaining: 0.62,
      burn_rate: 0.38,
      sli: 0.9962,
      p99_ms: 240,
      status: 'healthy' as const,
      status_reason: 'within_target' as const,
      bad: 1024.4,
      total: 269_000.2,
      allowed_bad: 2690.002,
    }

    it('reads as availability does: threshold and objective, budget, burn and runs out', () => {
      withBudget(measured, latencySlo)
      renderPage()
      expect(screen.getByRole('heading', { level: 1, name: 'POST /checkout latency' })).toBeInTheDocument()
      expect(screen.getByText('99% of requests under 300 ms · 30-day rolling · created by the SLO agent')).toBeInTheDocument()
      const answer = screen.getByRole('region', { name: 'Answer' })
      expect(within(answer).getByText(/^Under 300 ms, 30-day window/)).toHaveAttribute('title', 'Requests within about 2% of the threshold can count as under it, because latency is stored in histogram buckets, so the slow count can run a little low.')
      expect(within(answer).getByText('99.62%')).toBeInTheDocument()
      expect(within(answer).getByText('vs 99%')).toBeInTheDocument()
      expect(within(answer).getByText('Within objective')).toHaveClass('text-ok-text')
      expect(within(answer).getByText(/p99, last hour 240 ms/)).toBeInTheDocument()
      expect(within(answer).getByText('62.0%')).toBeInTheDocument()
      expect(within(answer).getByText('0.38×')).toBeInTheDocument()
      expect(within(answer).getByText('Runs out: not at this rate')).toBeInTheDocument()
      expect(within(answer).getByText(/^Healthy: 99\.62% of requests were under 300 ms over the 30-day window, within the 99% objective/)).toBeInTheDocument()
      const row = answer.firstElementChild as HTMLElement
      expect(row.style.getPropertyValue('--metric-cols')).toBe('4')
    })

    it('has the same charts and burn table, in its own words, and a p99 chart with no target', () => {
      withBudget(
        { ...measured, burn_windows: [row({ can_fire: false }), row({ long_window_hours: 6, short_window_minutes: 30, threshold: 6, long_burn_rate: 7, short_burn_rate: 7, enough_traffic: false })] },
        { ...latencySlo, objective: 0.92, statement: '92% of requests under 300 ms' },
      )
      series.buckets = [{ start: new Date(NOW - H).toISOString(), total: 150.4, errors: 2, bad: 12.2, sli: 0.988, burn_rate: 1.2, p99_ms: 310 }]
      renderPage()
      for (const name of ['Error budget left', 'Requests under 300 ms', 'Burn rate', 'Slow requests', 'p99 latency', 'Burn-rate alerts']) {
        expect(screen.getByRole('heading', { name })).toBeInTheDocument()
      }
      expect(screen.queryByRole('heading', { name: 'Errors' })).not.toBeInTheDocument()
      expect(screen.getByText(/12 over 300 ms in 150 requests/)).toBeInTheDocument()
      expect(screen.getByText(/to read alongside; the SLO counts slow requests, not this line/)).toBeInTheDocument()
      expect(screen.getByText(/on enough slow requests/)).toBeInTheDocument()
      expect(screen.getByText(/the burn-down always shows the 30-day window/)).toBeInTheDocument()
      expect(burnCells('1 h')[5]).toHaveTextContent("Can't fire at this objective")
      expect(burnCells('6 h')[5]).toHaveTextContent('Too few slow requests')
    })

    it('stays grey through warm-up, even reading At risk, and asks for its numbers to be read as young', () => {
      withBudget(
        { ...measured, status: 'at_risk', status_reason: 'alert_firing', warming_up: true, warming_up_until: new Date(NOW + 15 * H).toISOString(), budget_remaining: 0.1 },
        latencySlo,
      )
      history = { ...history, segments: [{ start: new Date(NOW - 2 * H).toISOString(), end: new Date(NOW).toISOString(), status: 'at_risk', avg_sli: 0.97 }] }
      renderPage()
      const answer = screen.getByRole('region', { name: 'Answer' })
      expect(within(answer).getByText('At risk')).toBeInTheDocument()
      expect(within(answer).getByText(/^Over 9 h so far/)).toBeInTheDocument()
      expect(within(answer).queryByText('Below objective')).not.toBeInTheDocument()
      const cells = within(screen.getByRole('group', { name: /status, / })).getAllByRole('button').map(c => c.getAttribute('aria-label') ?? '')
      expect(cells.some(c => /Warming up/.test(c))).toBe(true)
      expect(cells.some(c => /At risk/.test(c))).toBe(false)
    })

    it('reads a status slice as the share under the threshold', () => {
      withBudget(measured, latencySlo)
      renderPage()
      const cells = within(screen.getByRole('group', { name: /status, / })).getAllByRole('button').map(c => c.getAttribute('aria-label') ?? '')
      expect(cells.some(c => /99\.50% under 300 ms/.test(c))).toBe(true)
    })

    it('reads a spent budget on too few requests as At risk, with what was counted', () => {
      withBudget(
        { ...measured, budget_remaining: 0, sli: 0.9867, status: 'at_risk', status_reason: 'low_traffic', low_traffic: true, bad: 2, total: 150, allowed_bad: 1.5 },
        latencySlo,
      )
      renderPage()
      const answer = screen.getByRole('region', { name: 'Answer' })
      expect(within(answer).getByText('Too few requests to act on')).toBeInTheDocument()
      expect(within(answer).getByText(/but that's 2 slow requests in 150 requests\. Too few requests to act on, so no warning or freeze follows\. The budget allows only 1\.5 slow requests/)).toBeInTheDocument()
    })

    it('says No data from no requests in the window, never a 72-hour rule or a full budget', () => {
      withBudget({ budget_remaining: 1, burn_rate: null, status: 'no_data', status_reason: 'no_requests' }, latencySlo)
      renderPage()
      const answer = screen.getByRole('region', { name: 'Answer' })
      expect(within(answer).getByText('No requests in 30 days')).toBeInTheDocument()
      expect(within(answer).getByText('Objective 99%')).toBeInTheDocument()
      expect(within(answer).getByText('Not measured')).toBeInTheDocument()
      expect(screen.queryByText(/72 hours/)).not.toBeInTheDocument()
      expect(screen.queryByText('100.0%')).not.toBeInTheDocument()
    })

    it('modifies threshold and objective together, and previews what they would leave', async () => {
      withBudget(measured, latencySlo)
      previewAnswer = {
        objective: 0.999,
        threshold_ms: 300,
        statement: '99.9% of requests under 300 ms',
        statement_short: '99.9% under 300 ms',
        has_data: true,
        budget_remaining: 0,
        status: 'breached',
        status_reason: 'budget_spent',
        warming_up: false,
        low_traffic: false,
        sli: 0.9962,
        bad: 1024,
        total: 269000,
        allowed_bad: 269,
        burn_rate: 3.8,
        exhaustion_hours: null,
        covered_from: new Date(NOW - 4.5 * 24 * H).toISOString(),
        firing_rows: [row({ firing: true })],
      }
      renderPage()
      await userEvent.click(screen.getByRole('button', { name: 'Modify target' }))
      const dialog = screen.getByRole('dialog', { name: 'Modify target' })
      expect(within(dialog).getByText(/^Current target/)).toHaveTextContent('Current target 99% of requests under 300 ms')
      expect(within(dialog).getByLabelText('Threshold')).toHaveValue('300')
      const objective = within(dialog).getByLabelText('Objective')
      expect(objective).toHaveValue('99')
      expect(within(dialog).getByRole('button', { name: 'Save target' })).toBeDisabled()
      expect(within(dialog).getByText(/In milliseconds, from 0\.001\. Requests within about 2% of it can count as under\./)).toBeInTheDocument()
      expect(within(dialog).getByText(/Between 90% and 99\.9%\./)).toBeInTheDocument()

      await userEvent.clear(objective)
      await userEvent.type(objective, '99.95')
      expect(within(dialog).getByText('Enter a value between 90% and 99.9%.')).toBeInTheDocument()
      expect(within(dialog).getByRole('button', { name: 'Save target' })).toBeDisabled()

      await userEvent.clear(objective)
      await userEvent.type(objective, '99.9')
      expect(within(dialog).getByText('99.9% of requests under 300 ms')).toBeInTheDocument()
      expect(previewAsked).toHaveBeenLastCalledWith({
        service_name: 'checkout',
        operation_name: 'POST /checkout',
        slo_type: 'latency',
        target: 300,
        objective: 0.999,
        slo_id: 'slo-1',
      })
      expect(within(dialog).getByText(/allows 0\.1% of requests to be slower\./)).toHaveTextContent(/Over the window, 99\.62% were under 300 ms, so the budget would already be spent/)
      expect(within(dialog).getByText('Breached')).toBeInTheDocument()
      expect(within(dialog).getByText(/The 1 h \/ 5 min alert would fire\./)).toBeInTheDocument()
      expect(within(dialog).getByText('Budget measured over the last 4.5 of 30 days.')).toBeInTheDocument()

      await userEvent.click(within(dialog).getByRole('button', { name: 'Save target' }))
      expect(mutate).toHaveBeenCalledWith(
        { sloId: 'slo-1', body: { target: 300, objective: 0.999, reason: 'Changed on the SLO page' } },
        expect.anything(),
      )
    })

    it('says only if this lasts at a burn over 1 with no alert firing', () => {
      withBudget({ ...measured, burn_rate: 8, exhaustion_hours: null }, latencySlo)
      renderPage()
      const answer = screen.getByRole('region', { name: 'Answer' })
      expect(within(answer).getByText('8×')).toBeInTheDocument()
      expect(within(answer).getByText('Runs out: only if this lasts')).toBeInTheDocument()
    })

    describe('saved on a whole service', () => {
      const wide: SloInfo = { ...latencySlo, operation_name: null, name: 'checkout latency', unmeasurable_reason: 'needs_operation' }
      const unmeasured = { budget_remaining: 1, burn_rate: null, status: 'no_data' as const, status_reason: 'needs_operation' as const }

      it('says what it needs, not that nothing called it, and offers Remove and Create', async () => {
        withBudget(unmeasured, wide)
        renderPage()
        expect(screen.getByText('This SLO needs an operation')).toBeInTheDocument()
        expect(
          screen.getByText(/It covers all of checkout\. A latency SLO counts slow requests on one operation, so this one isn't measured and sets no zone, warning or freeze\. Remove it, and create one on the operation you care about\./),
        ).toBeInTheDocument()
        const answer = screen.getByRole('region', { name: 'Answer' })
        expect(within(answer).getByText("No data: this SLO covers all of checkout, so it isn't measured.")).toBeInTheDocument()
        expect(within(answer).queryByText(/No requests/)).not.toBeInTheDocument()
        expect(screen.queryByText(/route was renamed/)).not.toBeInTheDocument()
        // Nothing below the card: it isn't measured, so nothing there could say otherwise
        expect(screen.queryByText(/Charts and status follow/)).not.toBeInTheDocument()
        expect(screen.queryByRole('group', { name: /status, / })).not.toBeInTheDocument()
        for (const name of ['Error budget left', 'Slow requests', 'Burn rate', 'p99 latency', 'Burn-rate alerts']) {
          expect(screen.queryByRole('heading', { name })).not.toBeInTheDocument()
        }

        await userEvent.click(screen.getByRole('button', { name: 'Remove SLO' }))
        await userEvent.click(within(await screen.findByRole('alertdialog')).getByRole('button', { name: 'Keep' }))
        await userEvent.click(screen.getByRole('button', { name: 'Create SLO' }))
        expect(await screen.findByRole('dialog', { name: 'Create SLO' })).toBeInTheDocument()
      })

      it("puts focus back on the card's Create SLO when its dialog closes with Escape", async () => {
        withBudget(unmeasured, wide)
        renderPage()
        const opener = screen.getByRole('button', { name: 'Create SLO' })
        await userEvent.click(opener)
        expect(await screen.findByRole('dialog', { name: 'Create SLO' })).toBeInTheDocument()
        await userEvent.keyboard('{Escape}')
        await waitFor(() => expect(screen.queryByRole('dialog')).not.toBeInTheDocument())
        await waitFor(() => expect(opener).toHaveFocus())
      })

      it('explains Modify target instead of opening it', async () => {
        withBudget(unmeasured, wide)
        renderPage()
        await userEvent.click(screen.getByRole('button', { name: 'Modify target' }))
        expect(await screen.findByRole('status')).toHaveTextContent("Modify target isn't available. This SLO needs an operation.")
        expect(screen.queryByRole('dialog', { name: 'Modify target' })).not.toBeInTheDocument()
      })
    })

    it('says a correction leaves p99 as it was', () => {
      withBudget(measured, latencySlo)
      corrections = [{ start: new Date(NOW - 3 * H).toISOString(), end: new Date(NOW - 2 * H).toISOString() } as CorrectionWindowInfo]
      renderPage()
      expect(screen.getByText(/left out of the budget and burn\u2011rate alerts\. The status bar and charts, p99 included, still show what the service did\./)).toBeInTheDocument()
    })

    it('reads a quiet hour as that, with no p99 and no rate', () => {
      withBudget({ ...measured, p99_ms: null, burn_rate: null }, latencySlo)
      renderPage()
      const answer = screen.getByRole('region', { name: 'Answer' })
      expect(within(answer).getByText(/no requests in the last hour/)).toBeInTheDocument()
      expect(within(answer).getByText('Nothing counted in the last hour')).toBeInTheDocument()
      expect(within(answer).queryByText(/p99, last hour/)).not.toBeInTheDocument()
    })

    it('still lets you save when the preview has no answer', async () => {
      withBudget(measured, latencySlo)
      previewAnswer = null
      renderPage()
      await userEvent.click(screen.getByRole('button', { name: 'Modify target' }))
      const dialog = screen.getByRole('dialog', { name: 'Modify target' })
      const threshold = within(dialog).getByLabelText('Threshold')
      await userEvent.clear(threshold)
      await userEvent.type(threshold, '12.5')
      expect(within(dialog).getByText(/allows 1% of requests to be slower\.$/)).toBeInTheDocument()
      expect(within(dialog).queryByText(/Over the window/)).not.toBeInTheDocument()
      expect(within(dialog).getByRole('button', { name: 'Save target' })).toBeEnabled()
    })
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
    expect(dialog).toHaveTextContent('99.50% allows 0.5% of requests to fail: about 4 h of full outage in 30 days.')
    await userEvent.click(within(dialog).getByRole('button', { name: 'Save target' }))
    expect(mutate).toHaveBeenCalledWith(
      { sloId: 'slo-1', body: { target: 0.995, reason: 'Changed on the SLO page' } },
      expect.anything(),
    )
  })

  it.each([
    ['Escape', () => userEvent.keyboard('{Escape}')],
    ['Cancel', () => userEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Cancel' }))],
    ['Close', () => userEvent.click(within(screen.getByRole('dialog')).getByRole('button', { name: 'Close' }))],
  ])('puts focus back on Modify target when it closes with %s', async (_how, close) => {
    renderPage()
    const opener = screen.getByRole('button', { name: 'Modify target' })
    await userEvent.click(opener)
    expect(screen.getByRole('dialog', { name: 'Modify target' })).toBeInTheDocument()
    await close()
    expect(screen.queryByRole('dialog', { name: 'Modify target' })).not.toBeInTheDocument()
    await waitFor(() => expect(opener).toHaveFocus())
  })

  // The SLI from its counts, rounded once, through the helper the SLO page and the drill-down share:
  // 12,159 bad of 797,314 reads 98.48%, where the API's 0.98475 rounded again read 98.47%
  it('previews the current SLI from its counts, rounded once, as the page reads it', async () => {
    previewAnswer = {
      objective: 0.995,
      threshold_ms: null,
      statement: '99.5% availability',
      statement_short: '99.5%',
      has_data: true,
      budget_remaining: 0,
      status: 'breached',
      status_reason: 'budget_spent',
      warming_up: false,
      low_traffic: false,
      sli: 0.98475,
      bad: 12_159,
      total: 797_314,
      allowed_bad: 3986.57,
      burn_rate: 3.05,
      exhaustion_hours: null,
      covered_from: null,
      firing_rows: [],
    }
    renderPage()
    await userEvent.click(screen.getByRole('button', { name: 'Modify target' }))
    const dialog = screen.getByRole('dialog', { name: 'Modify target' })
    const field = within(dialog).getByLabelText('New availability target')
    await userEvent.clear(field)
    await userEvent.type(field, '99.5')
    expect(await within(dialog).findByText(/At the current SLI of 98\.48%,/)).toBeInTheDocument()
    expect(dialog).not.toHaveTextContent('98.47%')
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

  describe("the SLO agent's suggestion", () => {
    // The page reads the SLO agent's suggestions from its insights route, and shows the newest open one
    // for this SLO in the words of the notice it sent. These are the approved design's samples.
    const DAY = 24 * H
    const catalog: SloInfo = {
      ...checkout,
      name: 'shop-availability',
      service_name: 'shop',
      operation_name: 'GET /catalog',
      target: 0.995,
      objective: 0.995,
      statement: '99.5% availability',
      statement_short: '99.5%',
    }
    const exportLatency: SloInfo = {
      ...latencySlo,
      name: 'shop-latency',
      service_name: 'shop',
      operation_name: 'GET /export',
      target: 400,
      objective: 0.99,
      threshold_ms: 400,
      statement: '99% of requests under 400 ms',
      statement_short: '99% under 400 ms',
    }
    const TIGHTER = 'GET /catalog on shop could hold a tighter availability target'
    const TIGHTER_BODY =
      'Suggested target: 99.7% in place of 99.5%. Its hourly error rate fell to an average of 0.10% over the last 7 days, from 0.50% the 7 days before.'
    const AT_RISK = 'GET /catalog on shop may not hold its availability target'
    const AT_RISK_BODY =
      'Suggested target: 98.8% in place of 99%. Its hourly error rate rose to an average of 0.40% over the last 7 days, from 0.25% the 7 days before. Its target allows 1%.'
    const PAST_CAP = 'GET /export on shop may not hold its latency target'
    const PAST_CAP_BODY =
      '0.9% of requests over the last 14 days take about 900 ms, so 99% under 400 ms leaves 10% of the budget. Leaving half would take about 950 ms, over twice the normal p99 of 300 ms, so no new threshold is suggested.'
    const LINE = 'Nothing changes until you use Modify target.'
    const INSIGHTS = ['agent-insights', 'slo', 'slo-agent']

    const suggestion = (over: Partial<TargetRecommendation> = {}): TargetRecommendation => ({
      slo_id: 'slo-1',
      service: 'shop',
      operation: 'GET /catalog',
      slo_type: 'availability',
      old_target: 0.995,
      old_objective: 0.995,
      new_target: 0.997,
      direction: 'tighten',
      change_pct: 80,
      title: TIGHTER,
      body: TIGHTER_BODY,
      created_at: new Date(NOW - 2 * DAY).toISOString(),
      ...over,
    })
    const pastCap = (over: Partial<TargetRecommendation> = {}): TargetRecommendation =>
      suggestion({
        operation: 'GET /export',
        slo_type: 'latency',
        old_target: 400,
        old_objective: 0.99,
        current_target: 400,
        new_target: null,
        direction: 'loosen',
        change_pct: 200,
        title: PAST_CAP,
        body: PAST_CAP_BODY,
        created_at: new Date(NOW - 26 * H).toISOString(),
        ...over,
      })
    const healthy = { budget_remaining: 0.801, burn_rate: 0.2, sli: 0.999, status: 'healthy' as const, status_reason: 'within_target' as const }
    /** A local clock time on NOW's day, so a day-old suggestion's calendar day is the same wherever the tests run. */
    const today = (hours: number, minutes = 0) => new Date(NOW).setHours(hours, minutes, 0, 0)
    const lines = (note: HTMLElement) => Array.from(note.querySelectorAll('p'), p => p.textContent)

    /** Nothing shows once the page has the route's answer: no note, no empty box, no heading. */
    async function expectNoNote(client: QueryClient) {
      // The route has answered, or failed...
      await waitFor(() => expect(['success', 'error']).toContain(client.getQueryState(INSIGHTS)?.status))
      // ...and the page has it: the query tells the page on a timer it queued then, which runs before this one
      await act(() => new Promise(resolve => setTimeout(resolve, 0)))
      expect(screen.queryByRole('note')).not.toBeInTheDocument()
      expect(screen.queryByText(/^SLO agent ·/)).not.toBeInTheDocument()
      expect(screen.queryByText(LINE)).not.toBeInTheDocument()
    }

    // The clock stands still at NOW, so each age reads the same however long the run takes
    beforeEach(() => {
      vi.useFakeTimers({ toFake: ['Date'], now: NOW })
      withBudget(healthy, catalog)
    })
    afterEach(() => vi.useRealTimers())

    it("shows a tighter target under the status, in its notice's words, and that it changes nothing", async () => {
      recommendations = [suggestion()]
      renderPage()
      const note = await screen.findByRole('note')
      expect(lines(note)).toEqual(['SLO agent · 2 days ago', TIGHTER, TIGHTER_BODY, LINE])
      expect(within(note).getByText('2 days ago')).toHaveAttribute('datetime', suggestion().created_at)
      // Read-only: no button, no Apply, no link
      expect(within(note).queryByRole('button')).not.toBeInTheDocument()
      expect(within(note).queryByRole('link')).not.toBeInTheDocument()
      // Under the four status cells, before the range line
      const answer = screen.getByRole('region', { name: 'Answer' })
      expect(answer.compareDocumentPosition(note) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
      expect(note.compareDocumentPosition(screen.getByText('Charts and status follow the top-bar range:')) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    })

    it('shows a risk warning the same way, with what its target allows', async () => {
      withBudget({ ...healthy, budget_remaining: 0.618, burn_rate: 0.4, sli: 0.9962 }, { ...catalog, target: 0.99, objective: 0.99 })
      recommendations = [
        suggestion({
          old_target: 0.99, old_objective: 0.99, current_target: 0.99, new_target: 0.988, direction: 'loosen', change_pct: 60,
          title: AT_RISK, body: AT_RISK_BODY, created_at: new Date(NOW - 5 * H).toISOString(),
        }),
      ]
      renderPage()
      const note = await screen.findByRole('note')
      expect(lines(note)).toEqual(['SLO agent · 5 hours ago', AT_RISK, AT_RISK_BODY, LINE])
      expect(within(note).queryByRole('button')).not.toBeInTheDocument()
    })

    it("shows a latency warning past the cap with the agent's reason for a body, a day old as the bell reads it", async () => {
      withBudget({ ...healthy, budget_remaining: 0.096, burn_rate: 1.1, sli: 0.9909, status: 'at_risk' }, exportLatency)
      recommendations = [pastCap()]
      renderPage()
      const note = await screen.findByRole('note')
      expect(lines(note)).toEqual(['SLO agent · a day ago', PAST_CAP, PAST_CAP_BODY, LINE])
      expect(within(note).queryByRole('button')).not.toBeInTheDocument()
    })

    it.each([
      ['made earlier today', 23, 30, 22, 'SLO agent · 22 hours ago'],
      ['made the day before', 12, 0, 26, 'SLO agent · a day ago'],
      ['made two days back', 8, 0, 34, 'SLO agent · a day ago'],
    ])("says when in the bell's words, by its age and never rounded up, whatever day it was made (%s)", async (_, hour, minute, age, when) => {
      // 01:30 today seen at 23:30, 10:00 the day before seen at noon, 22:00 two days back seen at 08:00
      const clock = today(hour, minute)
      vi.setSystemTime(clock)
      recommendations = [suggestion({ created_at: new Date(clock - age * H).toISOString() })]
      renderPage()
      const note = await screen.findByRole('note')
      expect(lines(note)[0]).toBe(when)
    })

    it('reads the time as the agent writes it, with microseconds and an offset', async () => {
      const written = new Date(NOW - 5 * H).toISOString().replace('Z', '123+00:00') // e.g. 2026-11-11T05:00:00.123123+00:00
      recommendations = [suggestion({ created_at: written })]
      renderPage()
      const note = await screen.findByRole('note')
      expect(lines(note)[0]).toBe('SLO agent · 5 hours ago')
      expect(within(note).getByText('5 hours ago')).toHaveAttribute('datetime', written)
    })

    it('shows one just under the age limit, the 7-day repeat window', async () => {
      recommendations = [suggestion({ created_at: new Date(NOW - 7 * DAY + 60_000).toISOString() })]
      renderPage()
      expect(await screen.findByRole('note')).toHaveTextContent(TIGHTER)
    })

    it('shows nothing once it is 7 days old', async () => {
      recommendations = [suggestion({ created_at: new Date(NOW - 7 * DAY).toISOString() })]
      const { client } = renderPage()
      await expectNoNote(client)
    })

    it("reads the SLO agent's own repeat window when it is set", async () => {
      agentParams = { recommendation_repeat_hours: 24 }
      recommendations = [suggestion()]
      const { client, unmount } = renderPage()
      await expectNoNote(client)
      unmount()
      recommendations = [suggestion({ created_at: new Date(NOW - 5 * H).toISOString() })]
      renderPage()
      expect(await screen.findByRole('note')).toHaveTextContent('SLO agent · 5 hours ago')
    })

    it.each([
      ['to another value', 0.99],
      ['to the suggested value', 0.997],
    ])('ends when the target changes %s', async (_, target) => {
      withBudget(healthy, { ...catalog, target, objective: target })
      recommendations = [suggestion()]
      const { client } = renderPage()
      await expectNoNote(client)
    })

    it.each([
      ['threshold', { target: 450, threshold_ms: 450 }],
      ['objective', { objective: 0.995 }],
    ])("ends when a latency SLO's %s changes", async (_, change) => {
      withBudget(healthy, { ...exportLatency, ...change })
      recommendations = [pastCap()]
      const { client } = renderPage()
      await expectNoNote(client)
    })

    it('holds for the same target saved with float noise', async () => {
      withBudget(healthy, { ...catalog, target: 0.9990000000000001, objective: 0.9990000000000001 })
      recommendations = [suggestion({ old_target: 0.999, old_objective: 0.999 })]
      renderPage()
      expect(await screen.findByRole('note')).toHaveTextContent(TIGHTER)
    })

    it("shows nothing for another SLO's suggestion", async () => {
      recommendations = [suggestion({ slo_id: 'slo-2' })]
      const { client } = renderPage()
      await expectNoNote(client)
    })

    it.each([
      ['without a title or body', { title: undefined, body: undefined }],
      ['with them null', { title: null, body: null }],
    ])('shows nothing for one stored before its words were kept (%s)', async (_, words) => {
      recommendations = [suggestion(words)]
      const { client } = renderPage()
      await expectNoNote(client)
    })

    it('shows only the newest for the SLO', async () => {
      recommendations = [
        suggestion({ title: 'The older suggestion', created_at: new Date(NOW - 3 * DAY).toISOString() }),
        suggestion({ slo_id: 'slo-2', title: "Another SLO's", created_at: new Date(NOW - H).toISOString() }),
        suggestion({ created_at: new Date(NOW - DAY - 2 * H).toISOString() }),
      ]
      renderPage()
      const note = await screen.findByRole('note')
      expect(note).toHaveTextContent(TIGHTER)
      expect(screen.queryByText('The older suggestion')).not.toBeInTheDocument()
      expect(screen.queryByText("Another SLO's")).not.toBeInTheDocument()
    })

    it('brings back no older one when the newest has ended', async () => {
      recommendations = [
        suggestion({ title: 'The older suggestion', created_at: new Date(NOW - 3 * DAY).toISOString() }),
        suggestion({ old_target: 0.99, old_objective: 0.99, created_at: new Date(NOW - DAY).toISOString() }),
      ]
      const { client } = renderPage()
      await expectNoNote(client)
    })

    it("shows nothing when the SLO agent's suggestions can't be read", async () => {
      vi.mocked(api.getAgentInsights).mockRejectedValue(new Error('API error: 503'))
      recommendations = [suggestion()]
      const { client } = renderPage()
      await expectNoNote(client)
    })
  })
})
