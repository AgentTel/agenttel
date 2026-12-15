import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import type { ServiceInfo, TopologyData } from '@/api/client'

// Services: one page with a List and a Map view, one status from SLOs, shared
// filters and time range, all in the URL.

const svc = (over: Partial<ServiceInfo>): ServiceInfo => ({
  name: 'x',
  tier: 'standard',
  first_seen: '2026-10-22T01:05:00Z',
  last_seen: '2026-10-29T15:00:00Z',
  requests_per_second: 1,
  error_rate: 0.001,
  p99_ms: 100,
  health_score: 90,
  ...over,
})

const SERVICES: ServiceInfo[] = [
  svc({ name: 'storefront', status: 'healthy', slo_counts: { healthy: 1 }, health_score: 96.2 }),
  svc({ name: 'checkout', tier: 'critical', status: 'at_risk', slo_counts: { at_risk: 1, healthy: 1 }, status_since: '2026-10-29T13:42:00Z' }),
  svc({ name: 'fastapi-qa', status: 'no_slo', pending_proposals: 2 }),
  svc({ name: 'inventory', status: 'no_data', requests_per_second: 0, error_rate: null, p99_ms: null, health_score: null, slo_counts: { no_data: 1 } }),
  svc({ name: 'search', status: 'breached', slo_counts: { breached: 1 } }),
]

let servicesResult: { data?: ServiceInfo[]; isLoading: boolean; isError: boolean; refetch: () => void }
const topology: TopologyData = { nodes: [], edges: [], summary: {} as TopologyData['summary'] }

vi.mock('@/hooks/useServices', () => ({ useServices: () => servicesResult }))
vi.mock('@/hooks/useTopology', () => ({ useTopology: () => ({ data: topology, isLoading: false, isError: false, refetch: vi.fn() }) }))
vi.mock('@/components/services/ServiceMap', () => ({
  ServiceMap: ({ nodes, selected, onClearFilters }: { nodes: unknown[]; selected: string | null; onClearFilters?: () => void }) => (
    <div>
      service map, {nodes.length} nodes, selected {String(selected)}, {onClearFilters ? 'can clear' : 'no filters'}
    </div>
  ),
}))

import { ServicesViews } from '../ServicesViews'

function Where() {
  const { pathname, search } = useLocation()
  return <span data-testid="where">{pathname + search}</span>
}

function renderAt(url: string) {
  return render(
    <MemoryRouter initialEntries={[url]}>
      <Routes>
        <Route path="*" element={<><ServicesViews /><Where /></>} />
      </Routes>
    </MemoryRouter>,
  )
}

const rows = () => within(screen.getByRole('table', { name: 'Services' })).getAllByRole('row').slice(1)
const where = () => screen.getByTestId('where').textContent ?? ''

beforeEach(() => {
  servicesResult = { data: SERVICES, isLoading: false, isError: false, refetch: vi.fn() }
})

describe('Services', () => {
  it('answers first: how many services, and how many need you, over the range', () => {
    renderAt('/services')
    const answer = within(screen.getByText('5 services').closest('p')!)
    expect(answer.getByText('1 breached')).toBeInTheDocument()
    expect(answer.getByText('1 at risk')).toBeInTheDocument()
    expect(answer.getByText('1 with no SLO')).toBeInTheDocument()
    expect(answer.getByText('· last 1 hour')).toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Needs attention/ })).toHaveTextContent('2')
  })

  it('lists services worst first, with status from their SLOs', () => {
    renderAt('/services')
    expect(rows().map(r => within(r).getAllByRole('cell')[0]!.textContent)).toEqual([
      'search· standard',
      'checkout· critical',
      'storefront· standard',
      'fastapi-qa· standard',
      'inventory· standard',
    ])
    const checkout = rows()[1]!
    expect(within(checkout).getByText('At risk')).toBeInTheDocument()
    expect(within(checkout).getByText(/^since /)).toBeInTheDocument()
    expect(within(checkout).getByText('1 at risk · 1 healthy')).toBeInTheDocument()
    const noSlo = rows()[3]!
    expect(within(noSlo).getAllByText('No SLO')[0]).toBeInTheDocument()
    expect(within(noSlo).getByRole('link', { name: '2 proposals waiting' })).toHaveAttribute('href', '/decisions')
  })

  it('shows health as a plain number, and no numbers for a service with no requests', () => {
    renderAt('/services')
    const storefront = rows()[2]!
    expect(within(storefront).getByText('96')).not.toHaveClass('text-ok-text')
    const inventory = rows()[4]!
    expect(within(inventory).getAllByText('—').length).toBeGreaterThanOrEqual(3)
  })

  it('opens a service with the keyboard and keeps the range', async () => {
    renderAt('/services?from=now-6h&to=now')
    rows()[0]!.focus()
    await userEvent.keyboard('j{Enter}')
    expect(where()).toBe('/services/checkout?from=now-6h&to=now')
  })

  it('filters by name and by needing attention, in the URL', async () => {
    renderAt('/services')
    await userEvent.click(screen.getByRole('button', { name: /Needs attention/ }))
    expect(where()).toContain('attention=1')
    expect(rows()).toHaveLength(2)
    await userEvent.type(screen.getByRole('searchbox', { name: 'Filter services' }), 'check')
    expect(rows()).toHaveLength(1)
    expect(where()).toContain('q=check')
  })

  it('shows the map for ?view=map with its selection, and the list drops it', async () => {
    renderAt('/services?view=map&node=checkout&from=now-6h&to=now')
    expect(screen.getByText(/service map, 0 nodes, selected checkout, no filters/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'map' })).toHaveAttribute('aria-pressed', 'true')
    await userEvent.click(screen.getByRole('button', { name: 'list' }))
    expect(where()).toBe('/services?from=now-6h&to=now')
  })

  it('says no services match the filters, and clears them, in both views', async () => {
    for (const view of ['', '&view=map']) {
      const { unmount } = render(
        <MemoryRouter initialEntries={[`/services?q=nothing-like-this${view}`]}>
          <Routes>
            <Route path="*" element={<><ServicesViews /><Where /></>} />
          </Routes>
        </MemoryRouter>,
      )
      expect(screen.getByText('No services match these filters')).toBeInTheDocument()
      expect(screen.queryByText(/service map/)).not.toBeInTheDocument()
      await userEvent.click(screen.getByRole('button', { name: 'Clear filters' }))
      expect(where()).not.toContain('q=')
      unmount()
    }
  })

  it('says nothing needs attention rather than showing an empty map', () => {
    servicesResult = { data: SERVICES.filter(s => !['search', 'checkout'].includes(s.name)), isLoading: false, isError: false, refetch: vi.fn() }
    renderAt('/services?view=map&attention=1')
    expect(screen.getByText('No services match these filters')).toBeInTheDocument()
    expect(screen.getByText('Nothing is breached or at risk.')).toBeInTheDocument()
  })

  it('passes Clear filters to the map when filters are on', () => {
    renderAt('/services?view=map&q=check')
    expect(screen.getByText(/can clear/)).toBeInTheDocument()
  })

  it("doesn't say there are no services while they load or failed, on the map either", () => {
    servicesResult = { isLoading: true, isError: false, refetch: vi.fn() }
    const { unmount } = renderAt('/services?view=map')
    expect(screen.getByLabelText('Loading services')).toBeInTheDocument()
    expect(screen.queryByText('No services yet')).not.toBeInTheDocument()
    unmount()
    servicesResult = { isLoading: false, isError: true, refetch: vi.fn() }
    renderAt('/services?view=map')
    expect(screen.getByText("Couldn't load services")).toBeInTheDocument()
    expect(screen.queryByText('No services yet')).not.toBeInTheDocument()
  })

  it('asks for data when there are no services, and says when it failed', () => {
    servicesResult = { data: [], isLoading: false, isError: false, refetch: vi.fn() }
    const { unmount } = render(
      <MemoryRouter initialEntries={['/services']}>
        <ServicesViews />
      </MemoryRouter>,
    )
    expect(screen.getByText('No services yet')).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Connect your app' })).toHaveAttribute('href', '/settings/connect')
    unmount()
    servicesResult = { isLoading: false, isError: true, refetch: vi.fn() }
    renderAt('/services')
    expect(screen.getByText("Couldn't load services")).toBeInTheDocument()
  })
})

describe('Services: health and requests over the range', () => {
  // One span, failed, 7 minutes into the store's history: a rate would read 8.6/h
  const failing = svc({ name: 'billing-api', status: 'no_slo', requests_per_second: 1 / 420, requests: 1, error_rate: 1, p99_ms: 50, health_score: 0 })
  const busy = svc({ name: 'accounts', status: 'no_slo', requests_per_second: 9, requests: 32_400, error_rate: 0.0024, p99_ms: 161, health_score: 75.4 })
  const quiet = svc({ name: 'quiet', status: 'no_slo', requests_per_second: 0, requests: 0, error_rate: null, p99_ms: null, health_score: null })
  const few = svc({ name: 'few', status: 'no_slo', requests_per_second: 3 / 3600, requests: 3, error_rate: 0, p99_ms: 40, health_score: null })
  const cell = (name: string, column: number) =>
    within(rows().find(r => r.textContent?.startsWith(name))!).getAllByRole('cell')[column]!.textContent

  beforeEach(() => {
    servicesResult = { data: [failing, busy, quiet, few], isLoading: false, isError: false, refetch: vi.fn() }
  })

  it('shows one failed request as a count and its score of 0', () => {
    renderAt('/services')
    expect(cell('billing-api', 3)).toBe('1 request')
    expect(cell('billing-api', 4)).toBe('100.00%')
    expect(cell('billing-api', 6)).toBe('0')
  })

  it('leaves a busy service beside it as it was', () => {
    renderAt('/services')
    expect(cell('accounts', 3)).toBe('9/s')
    expect(cell('accounts', 6)).toBe('75')
  })

  it('says No data for a service with no requests in the range, never a score', () => {
    renderAt('/services')
    expect(cell('quiet', 3)).toBe('0 requests')
    expect(cell('quiet', 6)).toBe('No data')
  })

  it('gives a quiet service with too few requests to judge a count and no score', () => {
    renderAt('/services')
    expect(cell('few', 3)).toBe('3 requests')
    expect(cell('few', 6)).toBe('—')
  })

  it('reads — for Requests and Health while the telemetry store can’t answer, never 0 requests or No data', () => {
    // The store can't answer: the summary's figures and score are unknown (null), not none
    const down = svc({ name: 'down', status: 'no_slo', requests_per_second: null, requests: null, error_rate: null, p99_ms: null, health_score: null })
    servicesResult = { data: [busy, down], isLoading: false, isError: false, refetch: vi.fn() }
    renderAt('/services')
    expect(cell('down', 3)).toBe('—')
    expect(cell('down', 6)).toBe('—')
    const row = rows().find(r => r.textContent?.startsWith('down'))!
    expect(within(row).queryByText('0 requests')).toBeNull()
    expect(within(row).queryByText('No data')).toBeNull()
  })

  it('counts SLOs at risk or breached as needing attention, however few requests failed', () => {
    // A budget spent by one failed request reads at risk: it counts. A service with no SLO has
    // nothing at risk at any volume, so failing every request doesn't put it there.
    const lowVolumeAtRisk = svc({ name: 'payments', status: 'at_risk', requests_per_second: 1 / 3600, requests: 1, error_rate: 1, slo_counts: { at_risk: 1 } })
    servicesResult = { data: [failing, busy, lowVolumeAtRisk], isLoading: false, isError: false, refetch: vi.fn() }
    renderAt('/services')
    expect(screen.getByRole('button', { name: /Needs attention/ })).toHaveTextContent('1')
  })
})
