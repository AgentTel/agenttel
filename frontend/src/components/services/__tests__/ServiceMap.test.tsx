import { afterEach, describe, it, expect, vi } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useState } from 'react'
import type { TopologyEdge, TopologyNode } from '@/api/client'
import { ServiceMap, edgeListText, edgeText, nodeCaption, shortName } from '../ServiceMap'

const node = (id: string, over: Partial<TopologyNode> = {}): TopologyNode => ({
  id,
  name: id,
  tier: 'standard',
  health_score: 90,
  status: 'healthy',
  status_since: null,
  error_rate: 0.001,
  p99_latency_ms: 120,
  throughput_rpm: 120,
  requests_per_second: 2,
  operations_count: 2,
  has_active_incident: false,
  active_incident_id: null,
  slo_count: 1,
  agent_coverage: [],
  kind: 'service',
  ...over,
})

const edge = (source: string, target: string, over: Partial<TopologyEdge> = {}): TopologyEdge => ({
  source,
  target,
  requests_per_second: 3.1,
  error_rate: 0.002,
  p50_latency_ms: 40,
  p99_latency_ms: 610,
  has_regression: false,
  seen: true,
  declared: false,
  last_seen: null,
  ...over,
})

const NODES = [
  node('storefront'),
  node('checkout', { status: 'at_risk' }),
  node('fastapi-qa', { status: 'no_slo', slo_count: 0 }),
  node('postgres', { kind: 'database', status: 'unknown' }),
  node('orders-queue', { kind: 'messaging', status: 'unknown' }),
]
const EDGES = [
  edge('storefront', 'checkout'),
  edge('checkout', 'postgres'),
  edge('checkout', 'orders-queue', { seen: false, declared: true, requests_per_second: 0 }),
]

function Harness({
  nodes = NODES,
  edges = EDGES,
  onOpen = vi.fn(),
  onClearFilters,
}: {
  nodes?: TopologyNode[]
  edges?: TopologyEdge[]
  onOpen?: (s: string) => void
  onClearFilters?: () => void
}) {
  const [selected, setSelected] = useState<string | null>(null)
  return (
    <ServiceMap
      nodes={nodes}
      edges={edges}
      selected={selected}
      onSelect={setSelected}
      onOpen={onOpen}
      onClearFilters={onClearFilters}
      rangeLabel="Last 1 hour"
    />
  )
}

/** jsdom has no layout: report a fixed card width the way the browser would. */
function stubWidth(width: number) {
  vi.stubGlobal(
    'ResizeObserver',
    class {
      constructor(private cb: ResizeObserverCallback) {}
      observe() {
        this.cb([{ contentRect: { width } } as ResizeObserverEntry], this as unknown as ResizeObserver)
      }
      unobserve() {}
      disconnect() {}
    },
  )
}

afterEach(() => {
  vi.unstubAllGlobals()
  vi.useRealTimers()
})

describe('ServiceMap', () => {
  it('draws each node as a button named with its status or kind', () => {
    render(<Harness />)
    expect(screen.getByRole('button', { name: 'checkout, At risk' })).toHaveAttribute('data-status', 'at_risk')
    expect(screen.getByRole('button', { name: 'storefront, Healthy' })).toHaveAttribute('data-status', 'healthy')
    expect(screen.getByRole('button', { name: 'fastapi-qa, No SLO' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'postgres, Database' })).toHaveAttribute('data-status', 'database')
    expect(screen.getByRole('button', { name: 'orders-queue, Queue' })).toBeInTheDocument()
  })

  it('selects a node with Enter and shows who it calls and who calls it', async () => {
    render(<Harness />)
    screen.getByRole('button', { name: 'checkout, At risk' }).focus()
    await userEvent.keyboard('{Enter}')
    const panel = screen.getByRole('region', { name: 'checkout summary' })
    expect(within(panel).getByText('At risk')).toBeInTheDocument()
    expect(within(panel).getByRole('button', { name: 'postgres' })).toBeInTheDocument()
    expect(within(panel).getByText('declared, not seen')).toBeInTheDocument()
    expect(within(panel).getByText('Calls · last 10 min')).toBeInTheDocument()
    expect(within(panel).getByRole('button', { name: 'storefront' })).toBeInTheDocument()
    await userEvent.click(within(panel).getByRole('button', { name: 'Close' }))
    expect(screen.queryByRole('region', { name: 'checkout summary' })).not.toBeInTheDocument()
  })

  it("gives a selected service's requests as a count when too few to be a rate", async () => {
    const billing = node('billing-api', { status: 'no_slo', slo_count: 0, requests_per_second: 1 / 420, requests: 1, error_rate: 1, p99_latency_ms: 50 })
    render(<Harness nodes={[...NODES, billing]} edges={[...EDGES, edge('checkout', 'billing-api')]} />)
    screen.getByRole('button', { name: 'billing-api, No SLO' }).focus()
    await userEvent.keyboard('{Enter}')
    const panel = screen.getByRole('region', { name: 'billing-api summary' })
    expect(within(panel).getByText('1 request')).toBeInTheDocument()
    expect(within(panel).queryByText('8.6/h')).not.toBeInTheDocument()
  })

  it("gives an edge's calls as a count when too few to be a rate", () => {
    const one = edge('checkout', 'billing-api', { requests_per_second: 1 / 600, requests: 1, error_rate: 1 })
    expect(edgeText(one)[1]).toBe('1 request · 100.00% errors')
    expect(edgeListText(one)).toBe('1 request · 100.00%')
    const busy = edge('storefront', 'checkout', { requests_per_second: 3.1, requests: 1860 })
    expect(edgeText(busy)[1]).toBe('3.1/s · 0.20% errors')
    expect(edgeListText(edge('storefront', 'checkout'))).toBe('3.1/s · 0.20%')  // no count: the rate
  })

  it('is one tab stop: arrows move between nodes, Enter moves into the panel, Escape comes back', async () => {
    render(<Harness />)
    const nodes = NODES.map(n => screen.getByRole('button', { name: new RegExp(`^${n.id},`) }))
    expect(nodes.filter(n => n.getAttribute('tabindex') === '0')).toHaveLength(1)
    await userEvent.tab()
    const first = document.activeElement as HTMLElement
    expect(nodes).toContain(first)
    await userEvent.keyboard('{ArrowRight}')
    const second = document.activeElement as HTMLElement
    expect(second).not.toBe(first)
    expect(second.getAttribute('tabindex')).toBe('0')
    await userEvent.keyboard('{Enter}')
    const panel = screen.getByRole('region', { name: /summary$/ })
    expect(panel).toHaveFocus()
    await userEvent.keyboard('{Escape}')
    expect(screen.queryByRole('region', { name: /summary$/ })).not.toBeInTheDocument()
    expect(second).toHaveFocus()
  })

  it('opens a service page from its panel', async () => {
    const onOpen = vi.fn()
    render(<Harness onOpen={onOpen} />)
    await userEvent.click(screen.getByRole('button', { name: 'storefront, Healthy' }))
    await userEvent.click(screen.getByRole('button', { name: 'Open service page' }))
    expect(onOpen).toHaveBeenCalledWith('storefront')
  })

  it('tells databases apart: no SLOs, numbers from their callers', async () => {
    render(<Harness />)
    await userEvent.click(screen.getByRole('button', { name: 'postgres, Database' }))
    const panel = screen.getByRole('region', { name: 'postgres summary' })
    expect(within(panel).getByText(/have no SLOs of their own/)).toBeInTheDocument()
    expect(within(panel).queryByRole('button', { name: 'Open service page' })).not.toBeInTheDocument()
  })

  it('draws a declared call that traces never showed as dashed, and says so', () => {
    const { container } = render(<Harness />)
    const declared = container.querySelector('[data-edge="checkout->orders-queue"]')!
    expect(declared).toHaveAttribute('data-seen', 'false')
    expect(declared.querySelector('path')).toHaveAttribute('stroke-dasharray', '5 4')
    expect(edgeText(EDGES[2]!)).toEqual(['checkout → orders-queue', 'Declared, not seen in the last 10 min'])
    expect(edgeText(EDGES[0]!)[3]).toBe('Measured from traces, last 10 min')
  })

  it('says why there is no map when no trace crosses services, and still lists them', async () => {
    const onOpen = vi.fn()
    render(<Harness edges={[]} onOpen={onOpen} />)
    expect(screen.getByText('No calls between services seen yet')).toBeInTheDocument()
    expect(screen.getByText('traceparent')).toBeInTheDocument()
    const list = screen.getByRole('list', { name: 'Services' })
    // Services only: databases and queues have no page of their own
    expect(within(list).getAllByRole('button')).toHaveLength(3)
    await userEvent.click(within(list).getByRole('button', { name: /checkout/ }))
    expect(onOpen).toHaveBeenCalledWith('checkout')
  })

  it('leaves out calls to nodes the filters hide', () => {
    const { container } = render(<Harness nodes={NODES.filter(n => n.id !== 'postgres')} />)
    expect(container.querySelector('[data-edge="checkout->postgres"]')).toBeNull()
  })

  it('names what an unknown node is', () => {
    expect(nodeCaption(node('x', { kind: 'external', status: 'unknown' }))).toBe('External API')
    expect(nodeCaption(node('y', { status: 'unknown' }))).toBe('No status')
  })

  it('offers to clear the filters when they hide every service', async () => {
    const onClearFilters = vi.fn()
    render(<Harness nodes={[]} onClearFilters={onClearFilters} />)
    expect(screen.getByText('No services match these filters.')).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Clear filters' }))
    expect(onClearFilters).toHaveBeenCalledOnce()
  })

  it('says the filters hide the calls, not that traces lack context', () => {
    render(<Harness nodes={[node('fastapi-qa', { status: 'no_slo' })]} onClearFilters={vi.fn()} />)
    expect(screen.getByText('The filters hide every service with calls')).toBeInTheDocument()
    expect(screen.queryByText('No calls between services seen yet')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Clear filters' })).toBeInTheDocument()
  })

  it('draws a two-way call as two lines, one to each side', () => {
    const { container } = render(<Harness edges={[...EDGES, edge('checkout', 'storefront')]} />)
    const there = container.querySelector('[data-edge="storefront->checkout"] path')!.getAttribute('d')
    const back = container.querySelector('[data-edge="checkout->storefront"] path')!.getAttribute('d')
    const ys = (d: string | null) => (d ?? '').match(/-?\d+(\.\d+)?/g)!.map(Number).filter((_, i) => i % 2 === 1)
    // Both run between the same two nodes, at different heights
    expect(new Set(ys(there))).not.toEqual(new Set(ys(back)))
    expect(Math.abs(Math.min(...ys(there)) - Math.min(...ys(back)))).toBeGreaterThanOrEqual(14)
  })

  it('drops calls a node makes to itself and calls to nodes it was not given', () => {
    const { container } = render(<Harness edges={[...EDGES, edge('checkout', 'checkout'), edge('checkout', 'nowhere')]} />)
    expect(container.querySelector('[data-edge="checkout->checkout"]')).toBeNull()
    expect(container.querySelector('[data-edge="checkout->nowhere"]')).toBeNull()
    expect(container.querySelectorAll('[data-edge]')).toHaveLength(3)
  })

  for (const width of [1100, 800]) {
    it(`keeps its direction when the panel opens (card ${width} px)`, async () => {
      stubWidth(width)
      const { container } = render(<Harness />)
      const svg = () => container.querySelector('svg[data-orientation]')!
      expect(svg()).toHaveAttribute('data-orientation', 'horizontal')
      await userEvent.click(screen.getByRole('button', { name: 'checkout, At risk' }))
      expect(screen.getByRole('region', { name: 'checkout summary' })).toBeInTheDocument()
      expect(svg()).toHaveAttribute('data-orientation', 'horizontal')
    })
  }

  it('fits the map to the card, and offers the actual size when that is small', async () => {
    // A chain of 12 laid out left to right needs about 1,800 px
    stubWidth(900)
    const many = Array.from({ length: 12 }, (_, i) => node(`svc-${i}`))
    const chain = many.slice(1).map((n, i) => edge(`svc-${i}`, n.id))
    const { container } = render(<Harness nodes={many} edges={chain} />)
    const svg = container.querySelector('svg[data-orientation]')!
    expect(Number(svg.getAttribute('width'))).toBeLessThanOrEqual(900)
    await userEvent.click(screen.getByRole('button', { name: 'Actual size' }))
    expect(Number(svg.getAttribute('width'))).toBeGreaterThan(1700)
    expect(screen.getByRole('button', { name: 'Fit to width' })).toHaveAttribute('aria-pressed', 'true')
  })

  it('cuts a long name under its node and keeps it whole in the label and panel', async () => {
    const long = 'payments-provider-gateway-eu-west'
    render(<Harness nodes={[...NODES, node(long, { kind: 'external', status: 'unknown' })]} edges={[...EDGES, edge('checkout', long)]} />)
    expect(shortName(long)).toBe('payments-provider…')
    const button = screen.getByRole('button', { name: `${long}, External API` })
    expect(within(button).getByText('payments-provider…')).toBeInTheDocument()
    await userEvent.click(button)
    expect(screen.getByRole('region', { name: `${long} summary` })).toHaveTextContent(long)
  })

  it('never calls a call declared unless the SDK declared it', () => {
    vi.useFakeTimers({ toFake: ['Date'], now: new Date(2026, 9, 29, 14, 0) }) // '3 h ago' reads 'yesterday' once it crosses midnight
    const stale = edge('checkout', 'postgres', { seen: false, declared: false, last_seen: new Date(Date.now() - 3 * 3_600_000).toISOString() })
    expect(edgeText(stale)[1]).toBe('Not seen in the last 10 min')
    expect(edgeText(stale)[2]).toMatch(/^Last seen 3 h ago · \d\d:\d\d$/)
    expect(edgeListText(stale)).toBe('not seen')
    expect(edgeListText(EDGES[2]!)).toBe('declared, not seen')
    const { container } = render(<Harness edges={[EDGES[0]!, stale]} />)
    expect(container.querySelector('[data-edge="checkout->postgres"]')).toHaveAttribute('data-state', 'stale')
    expect(screen.getByText('Seen before, not in the last 10 min')).toBeInTheDocument()
    expect(screen.getByText('Declared, not seen in the last 10 min')).toBeInTheDocument()
  })
})
