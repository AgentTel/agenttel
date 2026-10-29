import { describe, it, expect, vi } from 'vitest'
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { useState } from 'react'
import type { TopologyEdge, TopologyNode } from '@/api/client'
import { ServiceMap, edgeText, nodeCaption } from '../ServiceMap'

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

function Harness({ nodes = NODES, edges = EDGES, onOpen = vi.fn() }: { nodes?: TopologyNode[]; edges?: TopologyEdge[]; onOpen?: (s: string) => void }) {
  const [selected, setSelected] = useState<string | null>(null)
  return <ServiceMap nodes={nodes} edges={edges} selected={selected} onSelect={setSelected} onOpen={onOpen} rangeLabel="Last 1 hour" />
}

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
    expect(within(panel).getByText('declared')).toBeInTheDocument()
    expect(within(panel).getByRole('button', { name: 'storefront' })).toBeInTheDocument()
    await userEvent.click(within(panel).getByRole('button', { name: 'Close' }))
    expect(screen.queryByRole('region', { name: 'checkout summary' })).not.toBeInTheDocument()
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
    expect(edgeText(EDGES[2]!)).toEqual(['checkout → orders-queue', 'Declared by the SDK, not seen in traces'])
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
})
