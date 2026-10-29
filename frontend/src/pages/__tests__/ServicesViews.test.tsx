import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import type { ServiceInfo, TopologyData } from '@/api/client'

// Services (mock 5): one page with a List and a Map view, one status from SLOs, shared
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
  ServiceMap: ({ nodes, selected }: { nodes: unknown[]; selected: string | null }) => (
    <div>
      service map, {nodes.length} nodes, selected {String(selected)}
    </div>
  ),
}))

import { ServicesViews } from '../ServicesViews'

function Where() {
  const { pathname, search } = useLocation()
  return <span data-testid="where">{pathname + search}</span>
}

function renderAt(url: string) {
  render(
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
    expect(screen.getByText(/service map, 0 nodes, selected checkout/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'map' })).toHaveAttribute('aria-pressed', 'true')
    await userEvent.click(screen.getByRole('button', { name: 'list' }))
    expect(where()).toBe('/services?from=now-6h&to=now')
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
