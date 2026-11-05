import { afterEach, describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import type { ServiceDetail as ServiceDetailInfo, SloInfo, SpanInfo, TopologyData } from '@/api/client'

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
vi.mock('@/hooks/useDeployments', () => ({ useDeployments: () => ({ data: [{ id: 'd', service: 'checkout', version: 'v2.3.1', deployed_at: new Date(NOW - H).toISOString() }] }) }))
vi.mock('@/hooks/useMetrics', async importOriginal => ({
  ...(await importOriginal<typeof import('@/hooks/useMetrics')>()),
  useRangeTimeseries: () => ({ data: [], isLoading: false }),
}))
vi.mock('@/api/client', async importOriginal => {
  const mod = await importOriginal<typeof import('@/api/client')>()
  return {
    ...mod,
    api: {
      ...mod.api,
      listAudit: vi.fn(async () => [
        { id: 'a1', agent_id: 'slo-agent', actor_label: 'SLO agent', action_label: 'Raised a burn-rate alert', description: 'POST /payments at 6.2×', status: 'executed', timestamp: new Date(NOW - 47 * 60_000).toISOString() },
      ]),
      listErrorTraces: vi.fn(async () => errorSpans),
      listSlowTraces: vi.fn(async () => []),
    },
  }
})
vi.mock('@/components/decisions', () => ({
  DecisionQueue: ({ service, empty }: { service?: string; empty?: import('react').ReactNode }) => (
    <div data-testid="queue">
      queue for {service}
      {empty}
    </div>
  ),
}))
vi.mock('@/contexts/ThemeContext', () => ({ useTheme: () => ({ resolvedTheme: 'light' }) }))
vi.mock('echarts-for-react/lib/core', () => ({ default: () => null }))

import { api } from '@/api/client'
import { ServiceDetail } from '../ServiceDetail'
import { ONE_ASK_THREE_WAYS, STORED_AS_THE_AGENTS } from './auditRows'

function Where() {
  const { pathname, search } = useLocation()
  return <span data-testid="where">{pathname + search}</span>
}

function renderAt(url = '/services/checkout') {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[url]}>
        <Routes>
          <Route path="/services/:serviceName" element={<><ServiceDetail /><Where /></>} />
          <Route path="*" element={<Where />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

afterEach(() => {
  vi.useRealTimers()
})

beforeEach(() => {
  vi.useFakeTimers({ toFake: ['Date'], now: NOW })
  serviceResult = { data: checkout, isLoading: false, isError: false, refetch: vi.fn() }
  slosResult = { data: SLOS, isLoading: false, isError: false, refetch: vi.fn() }
  proposalsResult = { data: [{ id: 'p', status: 'pending', service_name: 'checkout' }], isLoading: false, isError: false }
  topology = { nodes: [], edges: [], summary: {} as TopologyData['summary'] }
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

  it("gives a person's decision by its label alone in what the agents did; other rows keep their description", async () => {
    vi.mocked(api.listAudit).mockResolvedValueOnce([...ONE_ASK_THREE_WAYS, ...STORED_AS_THE_AGENTS])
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
