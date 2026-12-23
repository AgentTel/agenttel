import { afterEach, describe, it, expect, onTestFinished, vi, beforeEach } from 'vitest'
import { act, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import dayjs from 'dayjs'
import { QueryClient, QueryClientProvider, focusManager } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes, useLocation, useNavigate } from 'react-router-dom'
import type {
  AuditEntryInfo,
  AuditListParams,
  AuditPage,
  ServiceDetail as ServiceDetailInfo,
  SloInfo,
  SpanInfo,
  TopologyData,
} from '@/api/client'

// A service's page: status from its SLOs and since when, a verdict, the health
// score as a neutral number with its breakdown, numbers over the range, then the tabs.

const NOW = new Date(2026, 9, 29, 14, 0).getTime() // mid-afternoon: 'x h ago' reads 'yesterday' once it crosses midnight
const H = 3_600_000

const checkout: ServiceDetailInfo = {
  name: 'checkout',
  tier: 'critical',
  first_seen: new Date(NOW - 7 * 24 * H).toISOString(),
  last_seen: new Date(NOW).toISOString(),
  status: 'at_risk',
  status_since: new Date(NOW - 47 * 60_000).toISOString(),
  requests_per_second: 38.2,
  error_rate: 0.0013,
  p50_ms: 46,
  p99_ms: 520,
  health_score: 81.4,
  health_components: {
    error_rate: { score: 88, weight: 0.3 },
    latency: { score: 79, weight: 0.25 },
    throughput: { score: 100, weight: 0.1 },
    slo_compliance: { score: 57, weight: 0.2 },
    dependency_health: { score: 92, weight: 0.15 },
  },
  slo_counts: { at_risk: 1, healthy: 1 },
  pending_proposals: 1,
  health: { status: 'at_risk', operations: 2, avg_error_rate: 0.0013, max_p99_ms: 520 },
  operations: [
    { name: 'POST /payments', service_name: 'checkout', latency_p50_ms: 120, latency_p99_ms: 633, error_rate: 0.0064, throughput_rpm: 366 },
    { name: 'POST /cart', service_name: 'checkout', latency_p50_ms: 22, latency_p99_ms: 152, error_rate: 0.0002, throughput_rpm: 1182 },
  ],
  dependencies: [],
}

const SLOS: SloInfo[] = [
  {
    id: 'pay', name: 'pay', service_name: 'checkout', operation_name: 'POST /payments', slo_type: 'availability', target: 0.999, window_days: 30,
    budget_status: 'at_risk', budget_remaining: 0.142, burn_rate: 6.4, budget_exhaustion_hours: 16.2,
  },
  {
    id: 'q', name: 'q', service_name: 'search', operation_name: 'GET /q', slo_type: 'availability', target: 0.999, window_days: 30, budget_status: 'healthy',
  },
]

let serviceResult: { data?: ServiceDetailInfo; isLoading: boolean; isError: boolean; error?: Error | null; refetch: () => void }
let topology: TopologyData
const errorSpans: SpanInfo[] = [
  {
    id: 's1', span_id: 's1', trace_id: 't1', parent_span_id: null, service_name: 'checkout', operation_name: 'POST /payments', status_code: 2,
    is_error: true, start_time: new Date(NOW - 60_000).toISOString(), end_time: new Date(NOW).toISOString(), duration_ms: 1210,
    attributes: { 'http.response.status_code': 502 }, events: [],
  },
]

vi.mock('@/hooks/useServices', () => ({
  useService: () => serviceResult,
  useServiceStatusHistory: () => ({ data: { segments: [] }, isLoading: false, isError: false }),
}))
let slosResult: { data?: SloInfo[]; isLoading: boolean; isError: boolean; refetch: () => void }
let proposalsResult: { data?: { id: string; status: string; service_name: string }[]; isLoading: boolean; isError: boolean }

vi.mock('@/hooks/useSlos', () => ({
  useSlos: () => slosResult,
  useSloProposals: () => proposalsResult,
}))
vi.mock('@/hooks/useTopology', () => ({ useTopology: () => ({ data: topology, isLoading: false, isError: false, refetch: vi.fn() }) }))
// The service's deploys: by default one, an hour ago
let deployments: { id: string; service: string; version: string; deployed_at: string }[]
vi.mock('@/hooks/useDeployments', () => ({ useDeployments: () => ({ data: deployments }) }))
// Each chart's read, by its metric: its points and the plan the server read them with; none, by default. Or, with
// liveReads.on, the hook itself: a query of its own for each, read from api.getChartTimeseries
const { metricsReads, drawnOptions, liveReads } = vi.hoisted(() => ({
  metricsReads: {} as Record<string, { points: { timestamp: string; value: number }[]; meta: Record<string, unknown> | null }>,
  drawnOptions: [] as unknown[],
  liveReads: { on: false },
}))
vi.mock('@/hooks/useMetrics', async importOriginal => {
  const actual = await importOriginal<typeof import('@/hooks/useMetrics')>()
  return {
    ...actual,
    useRangeTimeseries: (...args: Parameters<typeof actual.useRangeTimeseries>) =>
      liveReads.on ? actual.useRangeTimeseries(...args) : { data: metricsReads[args[2]] ?? { points: [], meta: null }, isLoading: false },
  }
})
vi.mock('@/api/client', async importOriginal => {
  const mod = await importOriginal<typeof import('@/api/client')>()
  return {
    ...mod,
    api: {
      ...mod.api,
      listAuditPage: vi.fn(),
      getChartTimeseries: vi.fn(),
      listErrorTraces: vi.fn(async () => errorSpans),
      listSlowTraces: vi.fn(async () => []),
    },
  }
})
// The decision queue: a stand-in, by default. Or, with realQueue.on, the queue itself
const realQueue = vi.hoisted(() => ({ on: false }))
vi.mock('@/components/decisions', async importOriginal => {
  const { DecisionQueue } = await importOriginal<typeof import('@/components/decisions')>()
  return {
    DecisionQueue: (props: import('@/components/decisions').DecisionQueueProps) =>
      realQueue.on ? (
        <DecisionQueue {...props} />
      ) : (
        <div data-testid="queue">
          queue for {props.service}
          {props.empty}
        </div>
      ),
  }
})
vi.mock('@/contexts/ThemeContext', () => ({ useTheme: () => ({ resolvedTheme: 'light' }) }))
// The charts draw nothing in jsdom: each option a chart is handed is noted, as ECharts would draw it
vi.mock('echarts-for-react/lib/core', () => ({
  default: ({ option }: { option: unknown }) => {
    drawnOptions.push(option)
    return null
  },
}))

import { api } from '@/api/client'
import { OFF_FACE } from '@/ui/Button'
import { formatBucket } from '@/ui/timeBuckets'
import { headingLevels } from '../../test/headings'
import { ServiceDetail } from '../ServiceDetail'
import { ONE_ASK_THREE_WAYS, STORED_AS_THE_AGENTS } from './auditRows'

function Where() {
  const { pathname, search } = useLocation()
  return <span data-testid="where">{pathname + search}</span>
}

/** Goes somewhere else in the app, as the top bar's time control does. */
let go: (to: string) => void = () => {}
function Go() {
  const navigate = useNavigate()
  go = to => act(() => void navigate(to))
  return null
}

/** A row of what the agents did, as GET /api/audit serves it. */
function auditRow(over: Partial<AuditEntryInfo> & Pick<AuditEntryInfo, 'id'>): AuditEntryInfo {
  return {
    agent_id: 'slo-agent',
    action_type: 'propose_slo',
    description: '',
    status: 'executed',
    timestamp: new Date(NOW - 47 * 60_000).toISOString(),
    actor_kind: 'agent',
    actor_label: 'SLO agent',
    action_label: 'Proposed an SLO',
    service: 'checkout',
    ...over,
  }
}

/** One page of GET /api/audit: `next` is the cursor for the one after it, null on the last. */
function auditPage(data: AuditEntryInfo[], next: string | null = null, total = data.length): AuditPage {
  return { data, meta: { total, limit: 10, offset: 0, has_more: next != null, next_cursor: next } }
}

const BURN_ALERT = auditRow({ id: 'a1', action_type: 'burn_rate_alert', action_label: 'Raised a burn-rate alert', description: 'POST /payments at 6.2×' })

/** The newest 10 of 12 rows, then the 2 before them: a cycle's proposals above the notices it wrote first. */
const PROPOSALS = Array.from({ length: 10 }, (_, i) => auditRow({ id: `p${i}`, description: `GET /op${i}` }))
const NOTICES = [
  auditRow({ id: 'n0', action_type: 'recommend_target', action_label: 'Recommended a new SLO target', description: 'Suggested 99.7% in place of 99.5% for POST /payments availability.' }),
  auditRow({ id: 'n1', action_type: 'recommend_target', action_label: 'Recommended a new SLO target', description: 'Suggested 99.9% in place of 99.5% for POST /cart availability.' }),
]
const pagedAudit = async (params?: AuditListParams) =>
  params?.cursor === 'c1' ? auditPage(NOTICES, null, 12) : auditPage(PROPOSALS, 'c1', 12)

const auditCalls = () => vi.mocked(api.listAuditPage).mock.calls.map(([params]) => params)
const rowsOf = (list: HTMLElement) => within(list).getAllByRole('listitem').map(li => li.querySelector('span')!.textContent)
/** "What the agents did here", and what it reads out (its role=status, which shows nothing). */
const activity = () => screen.getByRole('heading', { name: 'What the agents did here' }).closest('.rounded-token') as HTMLElement
const saidIn = () => within(activity()).getByRole('status')

/** The page at `url`. Its reads aren't tried again unless `appRetries`, which leaves TanStack's own retries on, as the app does. */
function renderAt(url = '/services/checkout', { appRetries = false }: { appRetries?: boolean } = {}) {
  const client = new QueryClient({ defaultOptions: { queries: appRetries ? {} : { retry: false } } })
  const page = () => (
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[url]}>
        <Go />
        <Routes>
          <Route path="/services/:serviceName" element={<><ServiceDetail /><Where /></>} />
          <Route path="*" element={<Where />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>
  )
  const view = render(page())
  /** Draws the page again with what the hooks give now, as a refresh of the service's read does. */
  const redraw = () => view.rerender(page())
  return { ...view, client, redraw }
}

afterEach(() => {
  vi.useRealTimers()
  focusManager.setFocused(undefined)
})

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'], now: NOW })
  for (const metric of Object.keys(metricsReads)) delete metricsReads[metric]
  drawnOptions.length = 0
  deployments = [{ id: 'd', service: 'checkout', version: 'v2.3.1', deployed_at: new Date(NOW - H).toISOString() }]
  serviceResult = { data: checkout, isLoading: false, isError: false, refetch: vi.fn() }
  slosResult = { data: SLOS, isLoading: false, isError: false, refetch: vi.fn() }
  proposalsResult = { data: [{ id: 'p', status: 'pending', service_name: 'checkout' }], isLoading: false, isError: false }
  topology = { nodes: [], edges: [], summary: {} as TopologyData['summary'] }
  vi.mocked(api.listAuditPage).mockReset().mockResolvedValue(auditPage([BURN_ALERT]))
})

describe('Service page', () => {
  it('answers first: status, since when, and why', () => {
    renderAt()
    expect(screen.getByRole('heading', { level: 1, name: /checkout/ })).toBeInTheDocument()
    expect(screen.getByText(/· Version v2\.3\.1/)).toBeInTheDocument()
    const status = within(screen.getByLabelText('Status'))
    expect(status.getByText('At risk')).toBeInTheDocument()
    expect(status.getByText(/^since \d\d:\d\d \(47 min\)$/)).toBeInTheDocument()
    expect(status.getByText('POST /payments availability is at risk: 14.2% of its budget is left, and at this rate it runs out in 16 h.')).toBeInTheDocument()
  })

  it('shows the health score as a neutral number with its breakdown on click', async () => {
    renderAt()
    const button = screen.getByRole('button', { name: /Health 81/ })
    expect(button).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByRole('table', { name: 'Health score breakdown' })).not.toBeInTheDocument()
    await userEvent.click(button)
    expect(button).toHaveAttribute('aria-expanded', 'true')
    const table = screen.getByRole('table', { name: 'Health score breakdown' })
    expect(within(table).getByText('Error rate')).toBeInTheDocument()
    expect(within(table).getByText('30%')).toBeInTheDocument()
    expect(within(table).getByText('57')).toBeInTheDocument()
    const note = screen.getByText(
      'The health score weighs these parts. With failed requests it stays under 100 and never above the percentage of requests that succeeded. It is a neutral number: the status comes from SLOs.',
    )
    // The note keeps to the line length of the sentence above it
    expect(note).toHaveClass('max-w-[80ch]')
  })

  it('counts too few requests to be a rate, and shows no health score with too few to judge', () => {
    serviceResult = {
      data: { ...checkout, requests_per_second: 3 / 3600, requests: 3, error_rate: 0, health_score: null, health_components: {} },
      isLoading: false, isError: false, refetch: vi.fn(),
    }
    renderAt()
    expect(screen.getAllByText('3 requests').length).toBeGreaterThan(0)
    expect(screen.queryByRole('button', { name: /Health/ })).not.toBeInTheDocument()
  })

  it('shows a score of 0 for one failed request, and the request as a count', () => {
    serviceResult = {
      data: { ...checkout, requests_per_second: 1 / 420, requests: 1, error_rate: 1, health_score: 0 },
      isLoading: false, isError: false, refetch: vi.fn(),
    }
    renderAt()
    expect(screen.getAllByText('1 request').length).toBeGreaterThan(0)
    expect(screen.queryByText('8.6/h')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Health 0/ })).toBeInTheDocument()
  })

  // The service's read answers a store that can't answer with unknown numbers and no health score: the header's figures
  // and Health go with it on the next refresh, the breakdown too if it was open, and come back with the read after it
  it('a refresh the store can’t answer: the header’s figures read —, Health and its breakdown go; the next read the store answers brings them back', async () => {
    const { redraw } = renderAt()
    await userEvent.click(screen.getByRole('button', { name: /Health 81/ }))
    expect(screen.getByRole('table', { name: 'Health score breakdown' })).toBeInTheDocument()
    expect(screen.getByText('38.2/s')).toBeInTheDocument()

    serviceResult = {
      ...serviceResult,
      data: { ...checkout, requests_per_second: null, requests: null, error_rate: null, p50_ms: null, p99_ms: null, health_score: null, health_components: {} },
    }
    redraw()
    // Each of the header's tiles, by its label
    const tile = (label: string) => screen.getByText(label, { selector: '.text-xs.text-text-3' }).parentElement as HTMLElement
    for (const label of ['Requests', 'Errors', 'Latency P99']) expect(within(tile(label)).getByText('—')).toBeInTheDocument()
    // A store that can't answer is not a service with no requests
    expect(within(tile('Requests')).queryByText('0 requests')).toBeNull()
    expect(screen.queryByText(/^0 requests$/)).toBeNull()
    expect(screen.queryByText(/No requests in/)).toBeNull()
    expect(screen.queryByText('38.2/s')).toBeNull()
    expect(screen.getByText('P50 — · last 1 hour')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Health/ })).toBeNull()
    expect(screen.queryByRole('table', { name: 'Health score breakdown' })).toBeNull()
    expect(screen.queryByText(/The health score weighs these parts/)).toBeNull()

    serviceResult = { ...serviceResult, data: checkout }
    redraw()
    expect(screen.getByText('38.2/s')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Health 81/ })).toBeInTheDocument()
    expect(screen.getByRole('table', { name: 'Health score breakdown' })).toBeInTheDocument()
  })

  it('names the window on every number', () => {
    renderAt('/services/checkout?from=now-6h&to=now')
    expect(screen.getByText('38.2/s')).toBeInTheDocument()
    expect(screen.getAllByText('last 6 hours').length).toBeGreaterThan(0)
    expect(screen.getByText('errors ÷ requests, last 6 hours')).toBeInTheDocument()
    expect(screen.getByText('P50 46 ms · last 6 hours')).toBeInTheDocument()
  })

  it('lists decisions and what the agents did for this service', async () => {
    renderAt()
    // The one decision queue, filtered to this service, with its own empty line
    const queue = screen.getByTestId('queue')
    expect(queue).toHaveTextContent('queue for checkout')
    expect(within(queue).getByText('Nothing needs you for checkout.')).toBeInTheDocument()
    expect(within(queue).getByRole('link', { name: 'All decisions' })).toHaveAttribute('href', '/decisions')
    expect(await screen.findByText(/Raised a burn-rate alert: POST \/payments at 6\.2×/)).toBeInTheDocument()
  })

  it('keeps each decision card an h3, under the h2 over the queue', async () => {
    realQueue.on = true
    onTestFinished(() => {
      realQueue.on = false
      vi.restoreAllMocks()
    })
    vi.spyOn(api, 'listAgents').mockResolvedValue([])
    vi.spyOn(api, 'listApprovals').mockResolvedValue([])
    vi.spyOn(api, 'listProposalsByStatus').mockResolvedValue([
      {
        id: 'p', agent_id: 'slo-agent', service_name: 'checkout', operation_name: 'POST /cart', slo_type: 'availability', proposed_target: 0.999,
        reasoning: '', observed_baseline: 0.9998, headroom_pct: 0, created_at: new Date(NOW).toISOString(), status: 'pending',
      },
    ])
    renderAt()
    const section = screen.getByRole('region', { name: 'Decisions for checkout' })
    await within(section).findByRole('article', { name: 'checkout · POST /cart' })
    expect(headingLevels(section)).toEqual([2, 3])
  })

  it("gives a person's decision by its label alone in what the agents did; other rows keep their description", async () => {
    vi.mocked(api.listAuditPage).mockResolvedValueOnce(auditPage([...ONE_ASK_THREE_WAYS, ...STORED_AS_THE_AGENTS]))
    renderAt()
    const list = (await screen.findByText(/Asked to lift a freeze/)).closest('ul')!
    expect(within(list).getAllByRole('listitem').map(li => li.querySelector('span')!.textContent)).toEqual([
      'priya · Rejected a request to lift a freeze',
      'priya · Approved a request to lift a freeze',
      'Error Budget agent · Tried to lift a freeze: Lift the deployment freeze on checkout?',
      'Error Budget agent · Asked to lift a freeze: Lift the deployment freeze on checkout?',
      'Error Budget agent · Rejected a request to lift a freeze',
      'priya · Approved a request to lift a freeze',
    ])
  })

  it('offers Show 10 more in what the agents did only while the server has a next page', async () => {
    vi.mocked(api.listAuditPage).mockResolvedValue(auditPage(PROPOSALS, 'c1', 12))
    const { unmount } = renderAt()
    expect(await screen.findByRole('button', { name: 'Show 10 more' })).toBeInTheDocument()
    unmount()
    vi.mocked(api.listAuditPage).mockResolvedValue(auditPage(PROPOSALS, null))
    renderAt()
    await screen.findByText(/GET \/op9/)
    expect(screen.queryByRole('button', { name: /more/ })).not.toBeInTheDocument()
  })

  it('reads the next 10 rows with the cursor, the same service and range, below the first, and focuses the first new row', async () => {
    vi.mocked(api.listAuditPage).mockImplementation(pagedAudit)
    renderAt('/services/checkout?from=now-6h&to=now')
    await userEvent.click(await screen.findByRole('button', { name: 'Show 10 more' }))
    await screen.findByText(/POST \/cart availability/)

    const first = { service: 'checkout', from: 'now-6h', to: 'now', limit: 10 }
    expect(auditCalls()).toEqual([first, { ...first, cursor: 'c1' }])
    const list = screen.getByText(/GET \/op0/).closest('ul')!
    expect(rowsOf(list)).toEqual([
      ...PROPOSALS.map(p => `SLO agent · Proposed an SLO: ${p.description}`),
      'SLO agent · Recommended a new SLO target: Suggested 99.7% in place of 99.5% for POST /payments availability.',
      'SLO agent · Recommended a new SLO target: Suggested 99.9% in place of 99.5% for POST /cart availability.',
    ])
    // Focus isn't left on a button that's gone: it's on the first row added, and then the count is read out
    await waitFor(() => expect(within(list).getAllByRole('listitem')[10]).toHaveFocus())
    expect(screen.queryByRole('button', { name: /more/ })).not.toBeInTheDocument()
    await waitFor(() => expect(saidIn()).toHaveTextContent(/^Showing 12 of 12$/))
  })

  it('says Loading… while the next page loads, and keeps focus on the button until it is in', async () => {
    let release: (page: AuditPage) => void = () => {}
    vi.mocked(api.listAuditPage).mockImplementation(params =>
      params?.cursor ? new Promise<AuditPage>(resolve => (release = resolve)) : pagedAudit(params),
    )
    renderAt()
    const button = await screen.findByRole('button', { name: 'Show 10 more' })
    button.focus()
    await userEvent.keyboard('{Enter}')

    expect(await screen.findByRole('button', { name: 'Loading…' })).toBe(button)
    expect(button).toHaveAttribute('aria-disabled', 'true')
    expect(button).toHaveFocus()
    // Button's fade for a button that's off: on its face, so the ring focus draws stays whole
    expect(button.className).not.toMatch(/opacity/)
    expect(button.firstElementChild).toHaveClass(OFF_FACE)
    expect(saidIn()).toHaveTextContent(/^$/) // nothing read out until the rows are in

    release(auditPage(NOTICES, 'c2', 12))
    const list = (await screen.findByText(/POST \/cart availability/)).closest('ul')!
    await waitFor(() => expect(within(list).getAllByRole('listitem')[10]).toHaveFocus())
    expect(screen.getByRole('button', { name: 'Show 10 more' })).toHaveAttribute('aria-disabled', 'false')
    await waitFor(() => expect(saidIn()).toHaveTextContent(/^Showing 12 of 12$/))
  })

  describe('a reader who moves on while the next page loads', () => {
    /** Show 10 more pressed with the next page held, to be given with `cursor` for the one after it, or the last. */
    async function pressed(cursor: string | null) {
      let release: (page: AuditPage) => void = () => {}
      vi.mocked(api.listAuditPage).mockImplementation(params =>
        params?.cursor ? new Promise<AuditPage>(resolve => (release = resolve)) : pagedAudit(params),
      )
      renderAt()
      const button = await screen.findByRole('button', { name: 'Show 10 more' })
      await userEvent.click(button)
      expect(await screen.findByRole('button', { name: 'Loading…' })).toBe(button)
      const focus = vi.spyOn(HTMLElement.prototype, 'focus')
      const arrive = async () => {
        await act(async () => release(auditPage(NOTICES, cursor, 12)))
        const list = (await screen.findByText(/POST \/cart availability/)).closest('ul')!
        // The count is read out, moved on or not: after the focus move, so any has been made by then
        await waitFor(() => expect(saidIn()).toHaveTextContent(/^Showing 12 of 12$/))
        return within(list).getAllByRole('listitem')
      }
      return { button, focus, arrive }
    }
    afterEach(() => vi.mocked(HTMLElement.prototype.focus).mockRestore?.())

    it('nothing done meanwhile: focus goes to the first row added, scrolled to as ever', async () => {
      const { focus, arrive } = await pressed('c2')
      expect((await arrive())[10]).toHaveFocus()
      expect(focus.mock.calls).toEqual([[]])
    })

    it('Tab: focus stays where it went, nothing scrolls, and the count is read out', async () => {
      const { button, focus, arrive } = await pressed('c2')
      await userEvent.tab({ shift: true })
      const went = document.activeElement
      expect(went).not.toBe(button)
      focus.mockClear()
      await arrive()
      expect(went).toHaveFocus()
      expect(focus).not.toHaveBeenCalled()
    })

    it.each([
      ['the wheel', (el: HTMLElement) => fireEvent.wheel(el)],
      ['a pointer pressed', (el: HTMLElement) => fireEvent.pointerDown(el)],
    ])('%s: focus stays on the button, nothing scrolls, and the count is read out', async (_, input) => {
      const { button, focus, arrive } = await pressed('c2')
      input(button)
      await arrive()
      expect(button).toHaveFocus()
      expect(focus).not.toHaveBeenCalled()
    })

    it('a second press on the button asks for nothing more, and leaves focus on it', async () => {
      const { button, arrive } = await pressed('c2')
      await userEvent.click(button)
      expect(auditCalls()).toHaveLength(2)
      await arrive()
      expect(button).toHaveFocus()
    })

    it('the button gone with focus on it: the first row added takes focus, and nothing scrolls', async () => {
      const { focus, arrive } = await pressed(null)
      fireEvent.wheel(document.body)
      const rows = await arrive()
      expect(screen.queryByRole('button', { name: /more/ })).not.toBeInTheDocument()
      expect(rows[10]).toHaveFocus()
      expect(focus.mock.calls).toEqual([[{ preventScroll: true }]])
    })
  })

  it('moves focus to the last row when the next page comes back empty and the button goes', async () => {
    // Rows aged out of a range like "the last hour" between the two reads
    vi.mocked(api.listAuditPage).mockImplementation(async params =>
      params?.cursor ? auditPage([], null, 12) : auditPage(PROPOSALS, 'c1', 12),
    )
    renderAt()
    await userEvent.click(await screen.findByRole('button', { name: 'Show 10 more' }))
    await waitFor(() => expect(screen.queryByRole('button', { name: /more/ })).not.toBeInTheDocument())
    const list = screen.getByText(/GET \/op0/).closest('ul')!
    await waitFor(() => expect(within(list).getAllByRole('listitem')[9]).toHaveFocus())
    expect(saidIn()).toHaveTextContent(/^Showing 10 of 12$/)
  })

  it('reads out what a press brought, not a refresh that changes the total', async () => {
    vi.mocked(api.listAuditPage).mockImplementation(async params =>
      params?.cursor ? auditPage(NOTICES, 'c2', 12) : auditPage(PROPOSALS, 'c1', 12),
    )
    const { client } = renderAt()
    await userEvent.click(await screen.findByRole('button', { name: 'Show 10 more' }))
    await waitFor(() => expect(saidIn()).toHaveTextContent(/^Showing 12 of 12$/))

    // A person's decision elsewhere on the page reads every loaded page again: a new row, and the server now has 38
    const fresh = [auditRow({ id: 'new', description: 'GET /new' }), ...PROPOSALS.slice(0, 9)]
    vi.mocked(api.listAuditPage).mockImplementation(async params =>
      params?.cursor ? auditPage(NOTICES, 'c2', 38) : auditPage(fresh, 'c1', 38),
    )
    const calls = auditCalls().length
    await act(() => client.invalidateQueries({ queryKey: ['audit'] }))
    await screen.findByText(/GET \/new/)
    expect(auditCalls()).toHaveLength(calls + 2)
    expect(saidIn()).toHaveTextContent(/^Showing 12 of 12$/)
  })

  it('keeps the rows when the next page fails, says so under them and out loud, and offers it again', async () => {
    let fail: (error: Error) => void = () => {}
    vi.mocked(api.listAuditPage).mockImplementation(params =>
      params?.cursor ? new Promise<AuditPage>((_, reject) => (fail = reject)) : pagedAudit(params),
    )
    renderAt()
    const button = await screen.findByRole('button', { name: 'Show 10 more' })
    await userEvent.click(button)
    await waitFor(() => expect(auditCalls()).toHaveLength(2))
    fail(new Error('API error: 500'))

    const line = await screen.findByText("Couldn't load the audit log.", { selector: 'p' })
    expect(saidIn()).toHaveTextContent(/^Couldn't load the audit log\.$/)
    expect(screen.getByText(/GET \/op9/)).toBeInTheDocument()
    expect(button).toHaveFocus()

    // Pressed again: the line goes while it tries, and a second failure is read out again
    await userEvent.click(button)
    await waitFor(() => expect(line).not.toBeInTheDocument())
    expect(saidIn()).toHaveTextContent(/^$/)
    await waitFor(() => expect(auditCalls()).toHaveLength(3))
    fail(new Error('API error: 500'))
    await waitFor(() => expect(saidIn()).toHaveTextContent(/^Couldn't load the audit log\.$/))
    expect(screen.getByText("Couldn't load the audit log.", { selector: 'p' })).toBeInTheDocument()

    vi.mocked(api.listAuditPage).mockImplementation(pagedAudit)
    await userEvent.click(button)
    expect(await screen.findByText(/POST \/cart availability/)).toBeInTheDocument()
    expect(screen.queryByText("Couldn't load the audit log.")).not.toBeInTheDocument()
    await waitFor(() => expect(saidIn()).toHaveTextContent(/^Showing 12 of 12$/))
  })

  it('keeps the rows and the focused button through the refresh after a next page failed', async () => {
    vi.mocked(api.listAuditPage).mockImplementation(async params => {
      if (params?.cursor) throw new Error('API error: 500')
      return pagedAudit(params)
    })
    const { client } = renderAt()
    const button = await screen.findByRole('button', { name: 'Show 10 more' })
    await userEvent.click(button)
    await screen.findByText("Couldn't load the audit log.", { selector: 'p' })
    expect(button).toHaveFocus()

    // The minute's refresh, an agent's new row or the window's focus: with one page loaded, it reads page 1 again
    let release: (page: AuditPage) => void = () => {}
    vi.mocked(api.listAuditPage).mockImplementation(() => new Promise<AuditPage>(resolve => (release = resolve)))
    act(() => void client.invalidateQueries({ queryKey: ['audit'] }))
    await waitFor(() => expect(auditCalls()).toHaveLength(3))
    expect(auditCalls()[2]?.cursor).toBeUndefined()

    // While it reads: the rows, the same button and focus stay, and the line waits for the answer
    await waitFor(() => expect(screen.queryByText("Couldn't load the audit log.")).not.toBeInTheDocument())
    expect(screen.getByText(/GET \/op9/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Show 10 more' })).toBe(button)
    expect(button).toHaveFocus()

    await act(async () => release(auditPage(PROPOSALS, 'c1', 12)))
    await waitFor(() => expect(client.isFetching()).toBe(0))
    expect(screen.getByText(/GET \/op9/)).toBeInTheDocument()
    expect(button).toHaveFocus()
    expect(screen.queryByText("Couldn't load the audit log.")).not.toBeInTheDocument()
  })

  it('refreshes what the agents did every minute while 10 rows are loaded, and stops once you read further back', async () => {
    // Every timer this time, not the Date alone: an install already in place is kept, so drop it first
    vi.useRealTimers()
    vi.useFakeTimers({ shouldAdvanceTime: true, now: NOW })
    vi.mocked(api.listAuditPage).mockImplementation(async params =>
      params?.cursor ? auditPage(NOTICES, null, 12) : auditPage(PROPOSALS, 'c1', 12),
    )
    renderAt()
    await screen.findByRole('button', { name: 'Show 10 more' })
    await vi.advanceTimersByTimeAsync(30_000)
    expect(auditCalls()).toHaveLength(1)
    await vi.advanceTimersByTimeAsync(30_000)
    await vi.waitFor(() => expect(auditCalls()).toHaveLength(2))

    fireEvent.click(screen.getByRole('button', { name: 'Show 10 more' }))
    await screen.findByText(/POST \/cart availability/)
    const paged = auditCalls().length
    await vi.advanceTimersByTimeAsync(180_000)
    expect(auditCalls()).toHaveLength(paged)
    // Nor when the window comes back into focus
    act(() => {
      focusManager.setFocused(false)
      focusManager.setFocused(true)
    })
    await vi.advanceTimersByTimeAsync(1_000)
    expect(auditCalls()).toHaveLength(paged)
  })

  it('comes back from another tab at its first 10 rows, read again, and refreshing every minute again', async () => {
    vi.useRealTimers()
    vi.useFakeTimers({ shouldAdvanceTime: true, now: NOW })
    vi.mocked(api.listAuditPage).mockImplementation(async params =>
      params?.cursor ? auditPage(NOTICES, null, 12) : auditPage(PROPOSALS, 'c1', 12),
    )
    renderAt()
    fireEvent.click(await screen.findByRole('button', { name: 'Show 10 more' }))
    await screen.findByText(/POST \/cart availability/)

    fireEvent.click(screen.getByRole('tab', { name: /Operations/ }))
    fireEvent.click(screen.getByRole('tab', { name: /Overview/ }))
    const list = (await screen.findByText(/GET \/op0/)).closest('ul')!
    expect(rowsOf(list)).toHaveLength(10)
    expect(screen.queryByText(/POST \/cart availability/)).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Show 10 more' })).toBeInTheDocument()
    // Page 1 alone, with no cursor: not every page it had
    await vi.waitFor(() => expect(auditCalls()).toHaveLength(3))
    expect(auditCalls()[2]?.cursor).toBeUndefined()

    await vi.advanceTimersByTimeAsync(60_000)
    await vi.waitFor(() => expect(auditCalls()).toHaveLength(4))
    expect(auditCalls()[3]?.cursor).toBeUndefined()
  })

  it('starts a new range at its first 10 rows with nothing read out, and an earlier one again too', async () => {
    vi.mocked(api.listAuditPage).mockImplementation(pagedAudit)
    renderAt()
    await userEvent.click(await screen.findByRole('button', { name: 'Show 10 more' }))
    await waitFor(() => expect(saidIn()).toHaveTextContent(/^Showing 12 of 12$/))
    const paged = auditCalls().length

    go('/services/checkout?from=now-24h&to=now')
    await waitFor(() => expect(auditCalls()).toHaveLength(paged + 1))
    expect(auditCalls()[paged]).toEqual({ service: 'checkout', from: 'now-24h', to: 'now', limit: 10 })
    expect(auditCalls()[paged]?.cursor).toBeUndefined()
    let list = (await screen.findByText(/GET \/op0/)).closest('ul')!
    expect(rowsOf(list)).toHaveLength(10)
    expect(screen.getByRole('button', { name: 'Show 10 more' })).toBeInTheDocument()
    expect(saidIn()).toHaveTextContent(/^$/)

    // Back to the hour it read 2 pages of: its first page, read again
    go('/services/checkout')
    await waitFor(() => expect(auditCalls()).toHaveLength(paged + 2))
    expect(auditCalls()[paged + 1]).toEqual(auditCalls()[0])
    expect(auditCalls()[paged + 1]?.cursor).toBeUndefined()
    list = (await screen.findByText(/GET \/op0/)).closest('ul')!
    expect(rowsOf(list)).toHaveLength(10)
    expect(saidIn()).toHaveTextContent(/^$/)
  })

  it('keeps the tab in the URL, and the Operations tab joins each operation to its SLO', async () => {
    renderAt()
    await userEvent.click(screen.getByRole('tab', { name: /Operations/ }))
    expect(screen.getByTestId('where')).toHaveTextContent('tab=operations')
    const table = screen.getByRole('table', { name: 'checkout operations' })
    const payments = within(table).getByText('POST /payments').closest('tr')!
    expect(within(payments).getByText('At risk')).toBeInTheDocument()
    expect(within(payments).getByText('14.2%')).toBeInTheDocument()
    const cart = within(table).getByText('POST /cart').closest('tr')!
    expect(within(cart).getByText('No SLO')).toBeInTheDocument()
  })

  // Every budget cell gives its span when that's shorter than the window, in short units, with the SLO page's explanation on it
  it.each([
    ['operations', '1.1 of 30 days', 'checkout operations', 26.4, 'measured over 1.1 of 30 d'],
    ['operations', '18 hours of 30 days', 'checkout operations', 18.2, 'measured over 18 h of 30 d'],
    ['operations', 'the whole window', 'checkout operations', null, null],
    ['slos', '1.1 of 30 days', 'checkout SLOs', 26.4, 'measured over 1.1 of 30 d'],
    ['slos', 'the whole window', 'checkout SLOs', null, null],
  ])("says what each budget covers on the %s tab: %s", (tab, _, name, hours, span) => {
    const coveredFrom = hours === null ? null : new Date(NOW - hours * H).toISOString()
    slosResult = { ...slosResult, data: [{ ...SLOS[0]!, budget_covered_from: coveredFrom }, SLOS[1]!] }
    renderAt(`/services/checkout?tab=${tab}`)
    const payments = within(screen.getByRole('table', { name })).getAllByText(/POST \/payments/)[0]!.closest('tr')!
    expect(within(payments).getByText('14.2%')).toBeInTheDocument()
    if (span === null) {
      expect(within(payments).getByText('of 30 d · at risk')).toBeInTheDocument()
      expect(payments).not.toHaveTextContent('measured over')
    } else {
      const text = within(payments).getByText(span)
      expect(text).toHaveClass('cursor-help', 'border-dotted')
      expect(text).not.toHaveAttribute('tabindex') // not a Tab stop: the row keeps the ones it had
      expect(text).toHaveAttribute('title', expect.stringMatching(/^The telemetry store holds .+ of history for this SLO\. Older requests aren't counted\.$/))
      expect(payments).toHaveTextContent(new RegExp(`${span.replace('.', '\\.')}\\. .* · at risk`)) // the span, then its screen-reader text, then the status
    }
  })

  it('shows only this service\'s SLOs, with the same rows as the SLO list', async () => {
    renderAt('/services/checkout?tab=slos')
    const table = screen.getByRole('table', { name: 'checkout SLOs' })
    expect(within(table).getAllByRole('row')).toHaveLength(2)
    await userEvent.click(within(table).getByText('POST /payments availability'))
    expect(screen.getByTestId('where')).toHaveTextContent('/slos/pay')
  })

  it('opens Traces over what the tab just showed, or the chosen range', async () => {
    const { unmount } = renderAt('/services/checkout?tab=traces')
    expect(await screen.findByRole('link', { name: 'Open in Traces' })).toHaveAttribute(
      'href',
      '/traces?service=checkout&from=now-7d&to=now',
    )
    unmount()
    renderAt('/services/checkout?tab=traces&from=now-30d&to=now')
    expect(await screen.findByRole('link', { name: 'Open in Traces' })).toHaveAttribute(
      'href',
      '/traces?service=checkout&from=now-7d&to=now',
    )
  })

  it('opens Traces from an operation in the same range', async () => {
    renderAt('/services/checkout?tab=operations&from=now-24h&to=now')
    const row = (await screen.findAllByRole('row'))[1]!
    await userEvent.click(row)
    expect(screen.getByTestId('where')).toHaveTextContent('/traces?service=checkout&from=now-24h&to=now')
  })

  it('lists failed requests first in Traces', async () => {
    renderAt('/services/checkout?tab=traces')
    const row = (await screen.findByText('POST /payments')).closest('tr')!
    // Red means SLO state only: an error here is weighted, not red
    expect(within(row).getByText('Error')).not.toHaveClass('text-bad-text')
    expect(within(row).getByText('HTTP 502')).toBeInTheDocument()
    expect(within(row).getByText('1.2 s')).toBeInTheDocument()
  })

  it('says why there are no dependencies, and marks declared calls not seen', async () => {
    const { unmount } = renderAt('/services/checkout?tab=dependencies')
    expect(screen.getByText('No calls to or from other services seen yet')).toBeInTheDocument()
    unmount()
    topology = {
      nodes: [{ id: 'postgres', name: 'postgres', kind: 'database' } as TopologyData['nodes'][number]],
      edges: [
        { source: 'checkout', target: 'postgres', requests_per_second: 5.8, error_rate: 0.0002, p50_latency_ms: 3.1, p99_latency_ms: 18, has_regression: false, seen: true, declared: false, last_seen: null },
        { source: 'checkout', target: 'billing-api', requests_per_second: 1 / 600, requests: 1, error_rate: 1, p50_latency_ms: 50, p99_latency_ms: 50, has_regression: true, seen: true, declared: false, last_seen: null },
        { source: 'checkout', target: 'orders-queue', requests_per_second: 0, error_rate: 0, p50_latency_ms: 0, p99_latency_ms: 0, has_regression: false, seen: false, declared: true, last_seen: null },
        { source: 'storefront', target: 'checkout', requests_per_second: 0, error_rate: 0, p50_latency_ms: 0, p99_latency_ms: 0, has_regression: false, seen: false, declared: false, last_seen: new Date(NOW - 3 * H).toISOString() },
      ],
      summary: {} as TopologyData['summary'],
    }
    renderAt('/services/checkout?tab=dependencies&from=now-6h&to=now')
    const table = screen.getByRole('table', { name: 'Services checkout calls' })
    const pg = within(table).getByText('postgres').closest('tr')!
    expect(within(pg).getByText('Database')).toBeInTheDocument()
    expect(within(pg).getByText('5.8/s')).toBeInTheDocument()
    // One call is a count, not a rate
    const billing = within(table).getByText('billing-api').closest('tr')!
    expect(within(billing).getByText('1 request')).toBeInTheDocument()
    const queue = within(table).getByText('orders-queue').closest('tr')!
    expect(within(queue).getByText('Declared, not seen in the last 10 min')).toBeInTheDocument()
    // Seen within the day but not lately, and never declared: not called "declared"
    const caller = within(screen.getByRole('table', { name: 'Services that call checkout' })).getByText('storefront').closest('tr')!
    expect(within(caller).getByText(/^Not seen in the last 10 min · last seen /)).toBeInTheDocument()
    await userEvent.click(within(pg).getByText('postgres'))
    expect(screen.getByTestId('where')).toHaveTextContent('/services?view=map&node=postgres&from=now-6h&to=now')
  })

  it('says when a service is idle instead of drawing empty charts', () => {
    serviceResult = {
      data: { ...checkout, status: 'no_data', requests_per_second: 0, error_rate: null, p50_ms: null, p99_ms: null },
      isLoading: false, isError: false, refetch: vi.fn(),
    }
    renderAt()
    expect(screen.getByText('No requests in the last 1 hour')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Show last 7 days' })).toBeInTheDocument()
  })

  it('says its traffic is unknown while the telemetry store can’t answer, never that it had no requests', () => {
    serviceResult = {
      ...serviceResult,
      data: {
        ...checkout, status: 'no_slo', slo_counts: {}, requests_per_second: null, requests: null, error_rate: null, p50_ms: null, p99_ms: null,
        health_score: null, health_components: {},
      },
    }
    slosResult = { data: [], isLoading: false, isError: false, refetch: vi.fn() }
    renderAt()
    const status = within(screen.getByLabelText('Status'))
    expect(
      status.getByText(
        "No SLO yet, so nothing here can be at risk. The telemetry store isn't answering, so its traffic over the last 1 hour is unknown. The SLO agent has 1 proposal for it waiting in Decisions.",
      ),
    ).toBeInTheDocument()
    expect(screen.queryByText(/No requests in/)).toBeNull()
    expect(screen.queryByText(/^0 requests$/)).toBeNull()
  })

  it('rests the verdict and the SLO count on the summary while the SLOs load, never "No SLO"', () => {
    slosResult = { isLoading: true, isError: false, refetch: vi.fn() }
    proposalsResult = { isLoading: true, isError: false }
    renderAt()
    const status = within(screen.getByLabelText('Status'))
    expect(status.getByText(/^Its 2 SLOs: 1 at risk · 1 healthy\./)).toBeInTheDocument()
    expect(screen.queryByText(/No SLO yet/)).not.toBeInTheDocument()
    expect(screen.getByRole('tab', { name: /SLOs/ })).toHaveTextContent('SLOs2')
    expect(screen.getByText('1 at risk · 1 healthy')).toBeInTheDocument()
  })

  it('says when the SLO agent proposes SLOs for a service with none and nothing waiting', () => {
    slosResult = { data: [], isLoading: false, isError: false, refetch: vi.fn() }
    proposalsResult = { data: [], isLoading: false, isError: false }
    renderAt('/services/checkout?tab=slos')
    expect(screen.getByText('No SLOs for checkout')).toBeInTheDocument()
    expect(
      screen.getByText(
        'The SLO agent proposes an availability SLO for each of your entry operations once its requests show what target they support, and a latency SLO once it has 5 hours with requests.',
      ),
    ).toBeInTheDocument()
  })

  it('says when the SLOs failed to load, instead of "none"', () => {
    slosResult = { isLoading: false, isError: true, refetch: vi.fn() }
    renderAt('/services/checkout?tab=slos')
    expect(screen.getByText("Couldn't load SLOs")).toBeInTheDocument()
    expect(screen.queryByText(/No SLOs for checkout/)).not.toBeInTheDocument()
  })

  it('shows an idle operation as —, not 0 ms, and says when each was measured', async () => {
    serviceResult = {
      data: { ...checkout, operations: [{ ...checkout.operations[0]!, throughput_rpm: 0, latency_p99_ms: 0, last_seen: new Date(NOW - 2 * H).toISOString() }] },
      isLoading: false, isError: false, refetch: vi.fn(),
    }
    renderAt('/services/checkout?tab=operations')
    const row = within(screen.getByRole('table', { name: 'checkout operations' })).getByText('POST /payments').closest('tr')!
    expect(within(row).queryByText('0 ms')).not.toBeInTheDocument()
    expect(within(row).getAllByText('—').length).toBeGreaterThanOrEqual(3)
    expect(within(row).getByText(/2 h ago/)).toBeInTheDocument()
  })

  it('shows a busy operation the server has no p99 for as —, not 0 ms', async () => {
    // A plain OpenTelemetry app whose requests the live p99 hasn't measured: the API sends 0
    serviceResult = {
      data: { ...checkout, operations: [{ ...checkout.operations[0]!, latency_p50_ms: 0, latency_p99_ms: 0 }] },
      isLoading: false, isError: false, refetch: vi.fn(),
    }
    renderAt('/services/checkout?tab=operations')
    const table = screen.getByRole('table', { name: 'checkout operations' })
    const headers = within(table).getAllByRole('columnheader').map(h => h.textContent ?? '')
    const row = within(table).getByText('POST /payments').closest('tr')!
    const cell = (name: string) => within(row).getAllByRole('cell')[headers.findIndex(h => h.startsWith(name))]!
    expect(cell('Requests')).not.toHaveTextContent('—') // it's serving: the dash is the p50 and p99 alone
    expect(cell('P50')).toHaveTextContent(/^—$/)
    expect(cell('P99')).toHaveTextContent(/^—$/)
    expect(within(row).queryByText('0 ms')).not.toBeInTheDocument()
  })

  it('keeps the range on See on the map', () => {
    renderAt('/services/checkout?from=now-6h&to=now')
    expect(screen.getByRole('link', { name: 'See on the map' })).toHaveAttribute('href', '/services?view=map&node=checkout&from=now-6h&to=now')
  })

  it('opens a service whose name has a %', () => {
    serviceResult = { data: { ...checkout, name: 'a%b' }, isLoading: false, isError: false, refetch: vi.fn() }
    renderAt('/services/a%25b')
    expect(screen.getByRole('heading', { level: 1, name: /a%b/ })).toBeInTheDocument()
  })

  it('says when a service is not found', () => {
    serviceResult = { isLoading: false, isError: true, error: new Error('Service nope not found'), refetch: vi.fn() }
    renderAt('/services/nope')
    expect(screen.getByText('Service not found')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'All services' })).toHaveAttribute('href', '/services')
  })
})

// On the service page too, each chart's now is when the server read its series, the meta's as_of, so the dashed last
// segment, the tooltip's "in progress" and the hatch judge "still filling" by that one clock, the browser's ahead of it
// or behind it. They were all judged by the browser's clock before
describe('Service page charts, one clock: the series’ as_of', () => {
  const MIN = 60_000
  /** When the server read the series: half a minute into a minute. */
  const AS_OF = NOW + 30_000
  const iso = (t: number) => new Date(t).toISOString()
  type Drawn = { series: { name?: string; id?: string }[]; markArea?: unknown; tooltip: { formatter: (params: unknown[]) => string } }
  /** The option last drawn for the chart whose first series is `name`. */
  const drawn = (name: string) => [...drawnOptions].reverse().find(o => (o as Drawn).series?.[0]?.name === name) as Drawn & { series: { id?: string; markArea?: { data: { xAxis: number }[][] } }[] }
  const hatched = (name: string) => (drawn(name).series[0]?.markArea?.data ?? []).map(([a, b]) => [a?.xAxis, b?.xAxis])
  const dashed = (name: string) => drawn(name).series.some(s => s.id === 's0:partial')
  const tipAt = (name: string, t: number) => drawn(name).tooltip.formatter([{ seriesId: 's0', seriesName: name, value: [t, 1], axisValue: t, color: '#000' }])

  /**
   * Every chart's series as the server read it at AS_OF over the browser's last hour (the browser's clock `clock`): a
   * point each minute from the range's first to the last the server had, but for `missing` minutes.
   */
  function serve(clock: number, lastWithData: number, missing: number[], asOf = AS_OF) {
    const first = Math.floor((clock - 60 * MIN) / MIN) * MIN
    const points = []
    for (let t = first; t <= lastWithData; t += MIN) if (!missing.includes(t)) points.push({ timestamp: iso(t), value: 2 })
    const meta = { as_of: iso(asOf), from: iso(first), to: iso(Math.min(clock, asOf)), step_seconds: 60, resolution_seconds: 60, settle_seconds: 300, source: 'spans' }
    for (const metric of ['throughput_rpm', 'error_rate', 'latency_p99_ms', 'latency_p50_ms']) metricsReads[metric] = { points, meta }
  }
  const CHARTS = ['Requests/min', 'Errors', 'P99']

  it('the browser’s clock 10 minutes ahead: the minute the server read in still filling, dashed and in progress, and none after it hatched', () => {
    const clock = AS_OF + 10 * MIN
    vi.setSystemTime(clock)
    const live = Math.floor(AS_OF / MIN) * MIN
    const gap = live - 30 * MIN
    serve(clock, live, [gap])
    renderAt('/services/checkout?from=now-1h&to=now')
    for (const chart of CHARTS) {
      expect(dashed(chart)).toBe(true)
      expect(tipAt(chart, live)).toContain('in progress')
      // Only the closed gap: none of the minutes after the one filling up, which hadn't begun as the server read them
      expect(hatched(chart)).toEqual([[gap, gap + MIN]])
    }
  })

  it('the browser’s clock 10 minutes ahead, the minute the server read in with no point yet: not hatched, nor any after it', () => {
    const clock = AS_OF + 10 * MIN
    vi.setSystemTime(clock)
    const live = Math.floor(AS_OF / MIN) * MIN
    const gap = live - 30 * MIN
    serve(clock, live, [gap, live])
    renderAt('/services/checkout?from=now-1h&to=now')
    for (const chart of CHARTS) {
      expect(hatched(chart)).toEqual([[gap, gap + MIN]])
      expect(dashed(chart)).toBe(false)
    }
  })

  it('the browser’s clock 10 minutes behind: its last minute closed as the server read it, drawn solid, never in progress, hatched with no point', () => {
    const clock = AS_OF - 10 * MIN
    vi.setSystemTime(clock)
    const last = Math.floor(clock / MIN) * MIN
    const gap = last - 30 * MIN
    // With a point in its last minute: solid, not in progress
    serve(clock, last, [gap])
    const { unmount } = renderAt('/services/checkout?from=now-1h&to=now')
    for (const chart of CHARTS) {
      expect(dashed(chart)).toBe(false)
      expect(tipAt(chart, last)).not.toContain('in progress')
      expect(hatched(chart)).toEqual([[gap, gap + MIN]])
    }
    unmount()
    // With none: hatched to the range's end, as any closed minute with no data
    drawnOptions.length = 0
    serve(clock, last, [gap, last])
    renderAt('/services/checkout?from=now-1h&to=now')
    for (const chart of CHARTS) expect(hatched(chart)).toEqual([[gap, gap + MIN], [last, clock]])
  })

  // The platform's settle rule on this page too, SETTLE from each read's meta (settle_seconds). A
  // minute with no data that closed within 5 minutes of as_of is settling, and not hatched; past that it is. The
  // boundary is platform/drill.py's: as_of - its end < SETTLE is settling
  it.each([
    ['4:59', 4 * MIN + 59_000, false],
    ['5:00', 5 * MIN, true],
    ['5:01', 5 * MIN + 1000, true],
  ] as const)('a minute with no data that closed %s before as_of: hatched only once it has settled; none after it', (_, after, settled) => {
    vi.setSystemTime(AS_OF)
    // Read as the server had no point for a minute that closed `after` before, or any after it
    const empty = Math.floor((AS_OF - after) / MIN) * MIN - MIN
    const asOf = empty + MIN + after
    serve(AS_OF, empty - MIN, [], asOf)
    renderAt('/services/checkout?from=now-1h&to=now')
    for (const chart of CHARTS) expect(hatched(chart)).toEqual(settled ? [[empty, empty + MIN]] : [])
  })
})

// Past the minute horizon (a range starting over 7 days ago) the store answers from its hourly rollup whatever
// the ask, and each read's meta says so (step_seconds 3600). Each chart draws at the step its reads were answered at, as
// the SLO page does. Drawn at the 15 minutes it asked for, every hour between two points was hatched as no data, with a
// dot at each hour: a day of steady traffic read as an outage
describe('Service page charts, drawn at the step the store answered at', () => {
  const MIN = 60_000
  const QUARTER = 15 * MIN
  const iso = (t: number) => new Date(t).toISOString()
  type Series = { id?: string; name?: string; data?: [number, number | null][]; markArea?: { data: { xAxis: number }[][] } }
  type Drawn = { series: Series[]; tooltip: { formatter: (params: unknown[]) => string } }
  /** The option last drawn for the chart whose first series is `name`. */
  const drawn = (name: string) => [...drawnOptions].reverse().find(o => (o as Drawn).series?.[0]?.name === name) as Drawn
  const hatched = (name: string) => (drawn(name).series[0]?.markArea?.data ?? []).map(([a, b]) => [a?.xAxis, b?.xAxis])
  /** A series' line as the chart draws it: its points, with a null wherever it breaks. */
  const line = (chart: string, i = 0) => drawn(chart).series.find(s => s.id === `s${i}`)?.data ?? []
  const breaks = (chart: string, i = 0) => line(chart, i).filter(([, v]) => v == null).length
  /** Its points drawn as lone dots, with no data on either side. */
  const dots = (chart: string, i = 0) => drawn(chart).series.find(s => s.id === `s${i}:points`)?.data ?? []
  const tipAt = (name: string, t: number) => drawn(name).tooltip.formatter([{ seriesId: 's0', seriesName: name, value: [t, 1], axisValue: t, color: '#000' }])

  /** A day 10 days back, from this browser's midnight: the page asks for it in 15-minute buckets. */
  const FROM = new Date(2026, 9, 19).getTime()
  const TO = FROM + 24 * H
  const PAST_DAY = `/services/checkout?from=${iso(FROM)}&to=${iso(TO)}`
  const CHARTS = ['Requests/min', 'Errors', 'P99']
  const METRICS = ['throughput_rpm', 'error_rate', 'latency_p99_ms', 'latency_p50_ms']

  /** The meta a read was answered with, as of NOW: its step and resolution, in seconds. */
  const answer = (from: number, to: number, step: number, resolution: number) =>
    ({ as_of: iso(NOW), from: iso(Math.floor(from / (step * 1000)) * step * 1000), to: iso(to), step_seconds: step, resolution_seconds: resolution, settle_seconds: 300, source: 'spans' })
  /** The reads of `metrics`, a point every `stepMs` on the store's epoch grid over [from, to) but at `missing`; how many. */
  function serve(from: number, to: number, stepMs: number, meta: Record<string, unknown> | null, missing: number[] = [], metrics = METRICS) {
    const points = []
    for (let t = Math.floor(from / stepMs) * stepMs; t < to; t += stepMs) if (!missing.includes(t)) points.push({ timestamp: iso(t), value: 357 })
    for (const metric of metrics) metricsReads[metric] = { points, meta }
    return points.length
  }
  /** The hour `n` hours into the day's hourly grid (UTC's hours, so the first may start before this browser's midnight). */
  const hour = (n: number) => Math.floor(FROM / H) * H + n * H

  it('a 15-minute ask answered hourly (step_seconds 3600), a point every hour: nothing hatched, every line unbroken through the day', () => {
    const served = serve(FROM, TO, H, answer(FROM, TO, 3600, 3600))
    renderAt(PAST_DAY)
    for (const chart of CHARTS) {
      expect(hatched(chart)).toEqual([])
      expect(line(chart)).toHaveLength(served)
      expect(breaks(chart)).toBe(0)
      expect(dots(chart)).toEqual([])
    }
    expect(line('P99', 1)).toHaveLength(served)
    expect(breaks('P99', 1)).toBe(0)
  })

  it('answered hourly with three hours missing: just those hours hatched, each line broken there and nowhere else', () => {
    serve(FROM, TO, H, answer(FROM, TO, 3600, 3600), [hour(10), hour(11), hour(12)])
    renderAt(PAST_DAY)
    for (const chart of CHARTS) {
      expect(hatched(chart)).toEqual([[hour(10), hour(13)]])
      expect(breaks(chart)).toBe(1)
      expect(dots(chart)).toEqual([])
    }
  })

  it('names the hour the store answered on hover, and a deploy 40 minutes into it under the point nearest its time, the next hour’s', () => {
    const deployed = hour(14) + 40 * MIN
    deployments = [{ id: 'd2', service: 'checkout', version: 'v2.4.0', deployed_at: iso(deployed) }]
    serve(FROM, TO, H, answer(FROM, TO, 3600, 3600))
    renderAt(PAST_DAY)
    for (const chart of CHARTS) {
      expect(tipAt(chart, hour(14))).toContain(formatBucket(hour(14), H))
      expect(tipAt(chart, hour(14))).not.toContain('Deploy v2.4.0')
      expect(tipAt(chart, hour(15))).toContain(`Deploy v2.4.0 · ${dayjs(deployed).format('D MMM HH:mm')}`)
    }
  })

  it('a short range answered at the step it asked for (an hour at 60 s) still hatches a real hole, and breaks each line there', () => {
    const from = NOW - H
    const hole = [from + 20 * MIN, from + 21 * MIN, from + 22 * MIN]
    serve(from, NOW, MIN, answer(from, NOW, 60, 60), hole)
    renderAt('/services/checkout?from=now-1h&to=now')
    for (const chart of CHARTS) {
      expect(hatched(chart)).toEqual([[from + 20 * MIN, from + 23 * MIN]])
      expect(breaks(chart)).toBe(1)
    }
  })

  it('a read whose meta has no step_seconds (a server that doesn’t say): drawn at the step it asked for, a real hole still hatched', () => {
    // The envelope's own meta, and none of the read's
    const hole = FROM + 40 * QUARTER
    serve(FROM, TO, QUARTER, { timestamp: iso(NOW), request_id: 'r' }, [hole])
    renderAt(PAST_DAY)
    for (const chart of CHARTS) {
      expect(hatched(chart)).toEqual([[hole, hole + QUARTER]])
      expect(breaks(chart)).toBe(1)
    }
  })

  it('the latency chart’s two reads answered at different steps: drawn at the coarser, no hour hatched, neither line broken', () => {
    const p99 = serve(FROM, TO, H, answer(FROM, TO, 3600, 3600), [], ['latency_p99_ms'])
    const p50 = serve(FROM, TO, QUARTER, answer(FROM, TO, 900, 60), [], ['latency_p50_ms'])
    renderAt(PAST_DAY)
    expect(hatched('P99')).toEqual([])
    expect(line('P99', 0)).toHaveLength(p99)
    expect(line('P99', 1)).toHaveLength(p50)
    for (const i of [0, 1]) {
      expect(breaks('P99', i)).toBe(0)
      expect(dots('P99', i)).toEqual([])
    }
  })

  it('the other way round, P50 answered hourly and P99 at the 15 minutes asked: still the coarser, no hour hatched, neither line broken', () => {
    const p99 = serve(FROM, TO, QUARTER, answer(FROM, TO, 900, 60), [], ['latency_p99_ms'])
    const p50 = serve(FROM, TO, H, answer(FROM, TO, 3600, 3600), [], ['latency_p50_ms'])
    renderAt(PAST_DAY)
    expect(hatched('P99')).toEqual([])
    expect(line('P99', 0)).toHaveLength(p99)
    expect(line('P99', 1)).toHaveLength(p50)
    for (const i of [0, 1]) {
      expect(breaks('P99', i)).toBe(0)
      expect(dots('P99', i)).toEqual([])
    }
  })

  it('each chart at its own reads’ step: Errors answered hourly hatches nothing, Requests and Latency answered at the 15 minutes asked still hatch their real hole', () => {
    const hole = FROM + 40 * QUARTER
    serve(FROM, TO, QUARTER, answer(FROM, TO, 900, 60), [hole], ['throughput_rpm', 'latency_p99_ms', 'latency_p50_ms'])
    const errors = serve(FROM, TO, H, answer(FROM, TO, 3600, 3600), [], ['error_rate'])
    renderAt(PAST_DAY)
    for (const chart of ['Requests/min', 'P99']) {
      expect(hatched(chart)).toEqual([[hole, hole + QUARTER]])
      expect(breaks(chart)).toBe(1)
    }
    expect(breaks('P99', 1)).toBe(1)
    expect(hatched('Errors')).toEqual([])
    expect(line('Errors')).toHaveLength(errors)
    expect(breaks('Errors')).toBe(0)
    expect(dots('Errors')).toEqual([])
  })
})

describe('Service page charts, a read that fails', () => {
  /** Each card's reads, by metric. */
  const READS = { Requests: ['throughput_rpm'], Errors: ['error_rate'], Latency: ['latency_p99_ms', 'latency_p50_ms'] } as const
  type Title = keyof typeof READS
  const TITLES = Object.keys(READS) as Title[]
  const METRICS = TITLES.flatMap(t => [...READS[t]])
  /** Each chart's name, as the page gives it on its range, for the last hour. */
  const CHART: Record<Title, RegExp> = { Requests: /^checkout requests per minute/, Errors: /^checkout error rate/, Latency: /^checkout latency P99 and P50/ }
  /** The reads on their way, by metric, each waiting on the wire until the test answers it. */
  let wire: Record<string, { resolve: (v: unknown) => void; reject: (e: Error) => void }[]>

  beforeEach(() => {
    liveReads.on = true
    wire = {}
    vi.mocked(api.getChartTimeseries)
      .mockReset()
      .mockImplementation((_service, _operation, metric) => new Promise((resolve, reject) => (wire[metric] ??= []).push({ resolve, reject })) as never)
  })
  afterEach(() => {
    liveReads.on = false
  })

  const card = (title: Title) => screen.getByRole('heading', { level: 3, name: title }).closest('.rounded-token') as HTMLElement
  const placeholder = (title: Title) => card(title).querySelector<HTMLElement>('[aria-busy="true"]')
  const failed = (title: Title) => within(card(title)).queryByText(/Couldn't load this chart\. API error: 503/)
  const retry = (title: Title) => within(card(title)).getByRole('button', { name: 'Try again' })
  const chart = (title: Title) => within(card(title)).queryByRole('img', { name: CHART[title] })
  const noData = (title: Title) => within(card(title)).queryByText('No data in this range')
  const asked = () => vi.mocked(api.getChartTimeseries).mock.calls.map(([, , metric]) => metric)
  const POINTS = { points: [{ timestamp: new Date(NOW - 10 * 60_000).toISOString(), value: 2 }], meta: null }
  /** Lets the queries tell the page what they did: TanStack Query tells its observers a moment later. */
  const settle = () => act(async () => void (await new Promise(r => setTimeout(r, 20))))

  /** How a read is answered: in with a point, failed with "API error: 503", or failed with a message of its own. */
  type Answer = 'in' | 'fails' | { fails: string }
  /** Answers the read on its way for each metric. */
  async function answer(how: Partial<Record<string, Answer>>) {
    const metrics = Object.keys(how)
    await waitFor(() => metrics.forEach(m => expect(wire[m]?.length).toBeGreaterThan(0)))
    await act(async () => {
      for (const m of metrics) {
        const read = wire[m]!.shift()!
        const said = how[m]
        if (said === 'in') read.resolve(POINTS)
        else read.reject(new Error(said === 'fails' || said == null ? 'API error: 503' : said.fails))
      }
    })
    await settle()
  }
  const all = (how: 'in' | 'fails', but: Partial<Record<string, Answer>> = {}) => ({ ...Object.fromEntries(METRICS.map(m => [m, how])), ...but })

  /** A refresh nobody asked for, as the page's 30 s refetch makes one: every chart read again. */
  async function refresh(client: QueryClient) {
    const before = asked().length
    await act(async () => void client.refetchQueries({ queryKey: ['metrics'] }))
    await waitFor(() => expect(asked().length).toBe(before + METRICS.length))
    await settle()
  }

  it.each([
    ['Requests', 'throughput_rpm'],
    ['Errors', 'error_rate'],
    ['Latency', 'latency_p99_ms'],
    ['Latency', 'latency_p50_ms'],
  ] as const)('%s, its %s read failing: the failed state with Try again, never "No data in this range", kept through refreshes nobody asked for until a read succeeds; the other cards draw theirs', async (title, metric) => {
    const { client } = renderAt()
    for (const t of TITLES) expect(placeholder(t)).not.toBeNull()
    await answer(all('in', { [metric]: 'fails' }))
    expect(failed(title)).toBeInTheDocument()
    expect(noData(title)).toBeNull()
    expect(placeholder(title)).toBeNull()
    expect(chart(title)).toBeNull()
    const button = retry(title)
    for (const t of TITLES.filter(t => t !== title)) {
      expect(failed(t)).toBeNull()
      expect(chart(t)).toBeInTheDocument()
    }
    for (let i = 0; i < 2; i++) {
      await refresh(client)
      // On its way: no placeholder, the same failed state and Try again
      expect(placeholder(title)).toBeNull()
      expect(failed(title)).toBeInTheDocument()
      expect(retry(title)).toBe(button)
      expect(noData(title)).toBeNull()
      await answer(all('in', { [metric]: 'fails' }))
      expect(failed(title)).toBeInTheDocument()
      expect(retry(title)).toBe(button)
      expect(noData(title)).toBeNull()
    }
    await refresh(client)
    await answer(all('in'))
    expect(failed(title)).toBeNull()
    expect(chart(title)).toBeInTheDocument()
  })

  it('every read failing: each card its own failed state and Try again, and none blinks to loading on a refresh nobody asked for', async () => {
    const { client } = renderAt()
    await answer(all('fails'))
    for (const t of TITLES) {
      expect(failed(t)).toBeInTheDocument()
      expect(retry(t)).toBeInTheDocument()
      expect(noData(t)).toBeNull()
    }
    await refresh(client)
    for (const t of TITLES) {
      expect(placeholder(t)).toBeNull()
      expect(failed(t)).toBeInTheDocument()
    }
    // Requests in, the others failing again
    await answer(all('fails', { throughput_rpm: 'in' }))
    expect(chart('Requests')).toBeInTheDocument()
    expect(failed('Errors')).toBeInTheDocument()
    expect(failed('Latency')).toBeInTheDocument()
  })

  it('the Latency card waits for both its reads: P99 in and P50 on its way after a failure keeps the failed state; P50 in brings the chart', async () => {
    const { client } = renderAt()
    await answer(all('fails'))
    await refresh(client)
    await answer({ latency_p99_ms: 'in' })
    expect(placeholder('Latency')).toBeNull()
    expect(failed('Latency')).toBeInTheDocument()
    await answer({ latency_p50_ms: 'in' })
    expect(failed('Latency')).toBeNull()
    expect(chart('Latency')).toBeInTheDocument()
  })

  it('Try again in one card: its placeholder alone, holding focus, reading again only what failed in it; then its chart, with focus', async () => {
    const user = userEvent.setup()
    renderAt()
    await answer(all('fails', { latency_p99_ms: 'in' }))
    expect(failed('Latency')).toBeInTheDocument()
    const before = asked().length
    await user.click(retry('Latency'))
    await settle()
    expect(asked().slice(before)).toEqual(['latency_p50_ms'])
    expect(placeholder('Latency')).not.toBeNull()
    expect(placeholder('Latency')).toHaveFocus()
    expect(failed('Requests')).toBeInTheDocument()
    expect(failed('Errors')).toBeInTheDocument()
    await answer({ latency_p50_ms: 'in' })
    expect(chart('Latency')).toBeInTheDocument()
    expect(chart('Latency')).toHaveFocus()
  })

  it.each(TITLES)('%s, Try again that brings the figures: focus goes from Try again to the placeholder, then to the chart', async title => {
    const user = userEvent.setup()
    renderAt()
    await answer(all('fails'))
    await user.click(retry(title))
    await settle()
    expect(placeholder(title)).toHaveFocus()
    await answer(Object.fromEntries(READS[title].map(m => [m, 'in'])))
    expect(failed(title)).toBeNull()
    expect(chart(title)).toHaveFocus()
  })

  it('Try again failing again: the failed state back, Try again with focus', async () => {
    const user = userEvent.setup()
    renderAt()
    await answer(all('fails'))
    await user.click(retry('Errors'))
    await settle()
    expect(placeholder('Errors')).toHaveFocus()
    await answer({ error_rate: 'fails' })
    expect(placeholder('Errors')).toBeNull()
    expect(retry('Errors')).toHaveFocus()
  })

  // A refresh that fails once a card has drawn its figures says so the way a failed first load does: the old line, its
  // last segment dropping, would read as traffic falling off
  it.each([
    ['Requests', 'throughput_rpm'],
    ['Errors', 'error_rate'],
    ['Latency', 'latency_p99_ms'],
    ['Latency', 'latency_p50_ms'],
  ] as const)('%s, its %s read failing on a refresh after its figures came in: the failed state with Try again in place of the old line, kept through refreshes nobody asked for; the next read that succeeds brings the chart back', async (title, metric) => {
    const { client } = renderAt()
    await answer(all('in'))
    for (const t of TITLES) expect(chart(t)).toBeInTheDocument()
    await refresh(client)
    // On its way: the figures stay until the read is done, no placeholder
    expect(chart(title)).toBeInTheDocument()
    expect(placeholder(title)).toBeNull()
    await answer(all('in', { [metric]: 'fails' }))
    expect(failed(title)).toBeInTheDocument()
    expect(chart(title)).toBeNull()
    expect(noData(title)).toBeNull()
    expect(placeholder(title)).toBeNull()
    const button = retry(title)
    for (const t of TITLES.filter(t => t !== title)) {
      expect(failed(t)).toBeNull()
      expect(chart(t)).toBeInTheDocument()
    }
    await refresh(client)
    expect(placeholder(title)).toBeNull()
    expect(retry(title)).toBe(button)
    await answer(all('in', { [metric]: 'fails' }))
    expect(failed(title)).toBeInTheDocument()
    expect(retry(title)).toBe(button)
    // The store answers again: the next refresh brings the chart back, no reload
    await refresh(client)
    await answer(all('in'))
    expect(failed(title)).toBeNull()
    expect(chart(title)).toBeInTheDocument()
  })

  it('every read failing on a refresh after the figures came in: each card its own failed state, then each chart back with the next read that succeeds', async () => {
    const { client } = renderAt()
    await answer(all('in'))
    await refresh(client)
    await answer(all('fails'))
    for (const t of TITLES) {
      expect(failed(t)).toBeInTheDocument()
      expect(chart(t)).toBeNull()
    }
    await refresh(client)
    await answer(all('in'))
    for (const t of TITLES) {
      expect(failed(t)).toBeNull()
      expect(chart(t)).toBeInTheDocument()
    }
  })

  it.each(TITLES)('%s, Try again after a refresh failed with its figures in: its placeholder, holding focus, then its chart, with focus', async title => {
    const user = userEvent.setup()
    const { client } = renderAt()
    await answer(all('in'))
    await refresh(client)
    await answer(all('fails'))
    await user.click(retry(title))
    await settle()
    expect(placeholder(title)).not.toBeNull()
    expect(placeholder(title)).toHaveFocus()
    await answer(Object.fromEntries(READS[title].map(m => [m, 'in'])))
    expect(failed(title)).toBeNull()
    expect(chart(title)).toHaveFocus()
  })

  // With the app's own retries a refresh's read can take a minute to give up: the card says so at the read's first
  // failed try, as it tries again, and the try that succeeds brings the chart back
  it.each([
    ['Requests', 'throughput_rpm'],
    ['Errors', 'error_rate'],
    ['Latency', 'latency_p99_ms'],
  ] as const)('%s, with the app’s own retries: a refresh whose first try of %s fails shows the failed state while it tries again; the try that succeeds brings the chart back', async (title, metric) => {
    const { client } = renderAt('/services/checkout', { appRetries: true })
    await answer(all('in'))
    for (const t of TITLES) expect(chart(t)).toBeInTheDocument()
    await refresh(client)
    await answer(all('in', { [metric]: 'fails' }))
    // The read of that metric still trying: its card's old line gone, the failed state in its place
    expect(client.isFetching({ queryKey: ['metrics', 'range', 'checkout', '', metric] })).toBe(1)
    expect(failed(title)).toBeInTheDocument()
    expect(chart(title)).toBeNull()
    expect(placeholder(title)).toBeNull()
    for (const t of TITLES.filter(t => t !== title)) expect(chart(t)).toBeInTheDocument()
    // Its next try, a second later, succeeds
    await waitFor(() => expect(wire[metric]?.length).toBeGreaterThan(0), { timeout: 3000 })
    await answer({ [metric]: 'in' })
    expect(failed(title)).toBeNull()
    expect(chart(title)).toBeInTheDocument()
  })

  it('another range after a failure is a first load: each card shows its placeholder, then its figures', async () => {
    renderAt()
    await answer(all('fails'))
    go('/services/checkout?from=now-24h&to=now')
    for (const t of TITLES) {
      expect(placeholder(t)).not.toBeNull()
      expect(failed(t)).toBeNull()
    }
    await answer(all('in'))
    for (const t of TITLES) expect(within(card(t)).getByRole('img', { name: /Last 24 hours/ })).toBeInTheDocument()
  })

  // A chart drawn from more than one read shows its failed state when any of its reads fails; when the messages differ,
  // the first read's message shows (P99's)
  it.each([
    ['API error: 503', 'API error: 500'],
    ['API error: 500', 'API error: 503'],
  ])('the Latency card, its P99 read failing with %s and its P50 read with %s: the failed state, with the first read’s message, P99’s', async (p99Says, p50Says) => {
    renderAt()
    await answer(all('in', { latency_p99_ms: { fails: p99Says }, latency_p50_ms: { fails: p50Says } }))
    const says = retry('Latency').parentElement!
    expect(says).toHaveTextContent(`Couldn't load this chart. ${p99Says}`)
    expect(says).not.toHaveTextContent(p50Says)
    expect(chart('Latency')).toBeNull()
    expect(noData('Latency')).toBeNull()
  })

  it('the Latency card, only its P50 read failing: the failed state with its message and Try again, though P99 came in', async () => {
    renderAt()
    await answer(all('in', { latency_p50_ms: { fails: 'API error: 500' } }))
    expect(retry('Latency').parentElement).toHaveTextContent("Couldn't load this chart. API error: 500")
    expect(chart('Latency')).toBeNull()
    expect(noData('Latency')).toBeNull()
    expect(chart('Requests')).toBeInTheDocument()
    expect(chart('Errors')).toBeInTheDocument()
  })

  it('each chart takes focus from a script, as on the SLO page: outside the Tab order', async () => {
    renderAt()
    await answer(all('in'))
    for (const t of TITLES) expect(chart(t)).toHaveAttribute('tabindex', '-1')
  })
})

// The y axes at low traffic and with every request failing: Requests steps by whole requests, never 0, 0, 1, 1, 1, and
// Errors, a share of requests, never reads above 100%. Latency keeps its own axis
describe('Service page charts, their y axes', () => {
  const MIN = 60_000
  const iso = (t: number) => new Date(t).toISOString()
  type Axis = { min?: number; max?: number; interval?: number; minInterval?: number }
  /** The y axis of the option last drawn for the chart whose first series is `name`. */
  const yAxis = (name: string) => ([...drawnOptions].reverse().find(o => (o as { series?: { name?: string }[] }).series?.[0]?.name === name) as { yAxis: Axis }).yAxis
  /** Each metric's read over the last hour, a point a minute, its values in turn. */
  function serve(values: Record<string, number[]>) {
    const first = Math.floor((NOW - 60 * MIN) / MIN) * MIN
    const meta = { as_of: iso(NOW), from: iso(first), to: iso(NOW), step_seconds: 60, resolution_seconds: 60, settle_seconds: 300, source: 'spans' }
    for (const [metric, list] of Object.entries(values)) {
      metricsReads[metric] = { points: Array.from({ length: 60 }, (_, i) => ({ timestamp: iso(first + i * MIN), value: list[i % list.length]! })), meta }
    }
  }

  it('a request or two a minute: Requests steps by whole requests; Latency doesn’t', () => {
    serve({ throughput_rpm: [1, 2, 1], error_rate: [0, 0.5], latency_p99_ms: [120], latency_p50_ms: [40] })
    renderAt('/services/checkout?from=now-1h&to=now')
    expect(yAxis('Requests/min')).toMatchObject({ min: 0, minInterval: 1 })
    expect(yAxis('P99').minInterval).toBeUndefined()
  })

  it('every request failing: Errors ends at 100%, ticks every 25%', () => {
    serve({ throughput_rpm: [1], error_rate: [1], latency_p99_ms: [120], latency_p50_ms: [40] })
    renderAt('/services/checkout?from=now-1h&to=now')
    expect(yAxis('Errors')).toMatchObject({ min: 0, max: 1, interval: 0.25 })
    expect(yAxis('Errors').minInterval).toBeUndefined()
  })

  it('a few requests failing: Errors picks its own top below 100%', () => {
    serve({ throughput_rpm: [40], error_rate: [0, 0.02, 0.05], latency_p99_ms: [120], latency_p50_ms: [40] })
    renderAt('/services/checkout?from=now-1h&to=now')
    expect(yAxis('Errors')).toMatchObject({ min: 0, max: undefined, interval: undefined })
  })
})
