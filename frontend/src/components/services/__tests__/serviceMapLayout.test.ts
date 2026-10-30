import { describe, it, expect } from 'vitest'
import {
  assignLayers,
  edgeKey,
  layoutMap,
  NODE_BOX,
  offsetRoute,
  orderLayers,
  routeCurve,
  twoWayOffsets,
  TWO_WAY_BOW,
  VERTICAL_UNDER_PX,
  type LayoutEdge,
  type LayoutNode,
  type Point,
} from '../serviceMapLayout'

const nodes: LayoutNode[] = [
  { id: 'storefront', kind: 'service' },
  { id: 'checkout', kind: 'service' },
  { id: 'search', kind: 'service' },
  { id: 'accounts', kind: 'service' },
  { id: 'postgres', kind: 'database' },
  { id: 'payments', kind: 'external' },
]
const edges: LayoutEdge[] = [
  { source: 'storefront', target: 'checkout' },
  { source: 'storefront', target: 'search' },
  { source: 'checkout', target: 'accounts' },
  { source: 'checkout', target: 'payments' },
  { source: 'accounts', target: 'postgres' },
]

describe('service map layout', () => {
  it('puts callers before the services they call, by the longest path', () => {
    const layer = assignLayers(nodes, edges)
    expect(layer.get('storefront')).toBe(0)
    expect(layer.get('checkout')).toBe(1)
    expect(layer.get('search')).toBe(1)
    expect(layer.get('accounts')).toBe(2)
  })

  it('puts databases, queues and external APIs after every service', () => {
    const layer = assignLayers(nodes, edges)
    // checkout → payments alone would be layer 2; it goes after accounts' layer
    expect(layer.get('payments')).toBe(3)
    expect(layer.get('postgres')).toBe(3)
  })

  it('breaks cycles instead of looping', () => {
    const ring: LayoutEdge[] = [
      { source: 'a', target: 'b' },
      { source: 'b', target: 'c' },
      { source: 'c', target: 'a' },
    ]
    const layer = assignLayers([{ id: 'a' }, { id: 'b' }, { id: 'c' }], ring)
    expect([layer.get('a'), layer.get('b'), layer.get('c')]).toEqual([0, 1, 2])
  })

  it('orders a layer by its neighbours, so edges cross less', () => {
    const n: LayoutNode[] = [{ id: 'a' }, { id: 'b' }, { id: 'x' }, { id: 'y' }]
    const e: LayoutEdge[] = [
      { source: 'a', target: 'y' },
      { source: 'b', target: 'x' },
    ]
    const rows = orderLayers(n, e, assignLayers(n, e))
    expect(rows[1]!.indexOf('y')).toBe(rows[0]!.indexOf('a'))
    expect(rows[1]!.indexOf('x')).toBe(rows[0]!.indexOf('b'))
  })

  it('draws left to right when wide, top to bottom on a phone', () => {
    const wide = layoutMap(nodes, edges, 1000)
    expect(wide.vertical).toBe(false)
    expect(wide.positions.get('storefront')!.x).toBeLessThan(wide.positions.get('checkout')!.x)
    expect(wide.width).toBeGreaterThanOrEqual(1000)

    const phone = layoutMap(nodes, edges, VERTICAL_UNDER_PX - 170)
    expect(phone.vertical).toBe(true)
    expect(phone.positions.get('storefront')!.y).toBeLessThan(phone.positions.get('checkout')!.y)
    expect(phone.height).toBeGreaterThan(phone.width)
  })

  it('keeps room for the names when the container is narrow', () => {
    const many: LayoutNode[] = Array.from({ length: 8 }, (_, i) => ({ id: `s${i}` }))
    const chain: LayoutEdge[] = many.slice(1).map((n, i) => ({ source: `s${i}`, target: n.id }))
    const layout = layoutMap(many, chain, 700)
    const xs = many.map(n => layout.positions.get(n.id)!.x)
    expect(xs[1]! - xs[0]!).toBeGreaterThanOrEqual(150)
    expect(layout.width).toBeGreaterThan(700)
  })

  describe('edges that cross layers', () => {
    const map: LayoutNode[] = [
      { id: 'storefront', kind: 'service' },
      { id: 'checkout', kind: 'service' },
      { id: 'accounts', kind: 'service' },
      { id: 'redis', kind: 'database' },
      { id: 'postgres', kind: 'database' },
    ]
    const calls: LayoutEdge[] = [
      { source: 'storefront', target: 'checkout' },
      { source: 'checkout', target: 'accounts' },
      { source: 'storefront', target: 'accounts' },
      { source: 'storefront', target: 'redis' },
      { source: 'checkout', target: 'postgres' },
      { source: 'accounts', target: 'postgres' },
    ]
    const bezier = (a: Point, c1: Point, c2: Point, b: Point, t: number): Point => {
      const u = 1 - t
      return {
        x: u ** 3 * a.x + 3 * u * u * t * c1.x + 3 * u * t * t * c2.x + t ** 3 * b.x,
        y: u ** 3 * a.y + 3 * u * u * t * c1.y + 3 * u * t * t * c2.y + t ** 3 * b.y,
      }
    }
    const inside = (p: Point, c: Point) =>
      p.x > c.x + NODE_BOX.left && p.x < c.x + NODE_BOX.right && p.y > c.y + NODE_BOX.top && p.y < c.y + NODE_BOX.bottom

    it('gives an edge one point in each layer it crosses', () => {
      const layout = layoutMap(map, calls, 1000)
      expect(layout.routes.get('storefront->accounts')).toHaveLength(3)
      expect(layout.routes.get('storefront->redis')).toHaveLength(4)
      expect(layout.routes.get('storefront->checkout')).toHaveLength(2)
    })

    for (const width of [1000, 400]) {
      it(`keeps every route clear of the nodes it doesn't join (${width} px)`, () => {
        const layout = layoutMap(map, calls, width)
        for (const e of calls) {
          const route = layout.routes.get(edgeKey(e))!
          // Its own points sit in their own layer's slot, never on another node
          for (const p of route.slice(1, -1)) {
            for (const n of map) expect(inside(p, layout.positions.get(n.id)!), `${edgeKey(e)} point on ${n.id}`).toBe(false)
          }
          // And the drawn curve passes no other node
          for (const piece of routeCurve(route, layout.vertical, 26, 28)) {
            for (let t = 0; t <= 1; t += 0.05) {
              const p = bezier(piece.a, piece.c1, piece.c2, piece.b, t)
              for (const n of map) {
                if (n.id === e.source || n.id === e.target) continue
                expect(inside(p, layout.positions.get(n.id)!), `${edgeKey(e)} crosses ${n.id}`).toBe(false)
              }
            }
          }
        }
      })
    }
  })

  describe('odd inputs and size', () => {
    it('lays out nothing for no nodes', () => {
      const layout = layoutMap([], [], 900)
      expect(layout.positions.size).toBe(0)
      expect(layout.routes.size).toBe(0)
      expect(layout.layers).toBe(0)
      expect(layout.height).toBe(0)
      expect(orderLayers([], [], new Map())).toEqual([])
    })

    it('drops a self-loop and a call to a node it was not given', () => {
      const layout = layoutMap(
        [{ id: 'a' }, { id: 'b' }],
        [
          { source: 'a', target: 'a' },
          { source: 'a', target: 'nowhere' },
          { source: 'a', target: 'b' },
        ],
        900,
      )
      expect([...layout.routes.keys()]).toEqual(['a->b'])
      expect(layout.positions.has('nowhere')).toBe(false)
    })

    it('puts two-way calls on opposite sides', () => {
      const calls = [
        { source: 'a', target: 'b' },
        { source: 'b', target: 'a' },
        { source: 'a', target: 'c' },
      ]
      const off = twoWayOffsets(calls)
      expect(off.get('a->b')).toBe(TWO_WAY_BOW)
      expect(off.get('b->a')).toBe(-TWO_WAY_BOW)
      expect(off.has('a->c')).toBe(false)
      const layout = layoutMap([{ id: 'a' }, { id: 'b' }, { id: 'c' }], calls, 900)
      const there = offsetRoute(layout.routes.get('a->b')!, false, off.get('a->b')!)
      const back = offsetRoute(layout.routes.get('b->a')!, false, off.get('b->a')!)
      expect(Math.abs(there[0]!.y - back[back.length - 1]!.y)).toBe(2 * TWO_WAY_BOW)
    })

    it('puts nodes with no calls in a grid under the graph', () => {
      const lone = Array.from({ length: 9 }, (_, i) => ({ id: `lone-${i}` }))
      const layout = layoutMap([{ id: 'a' }, { id: 'b' }, ...lone], [{ source: 'a', target: 'b' }], 900)
      expect(layout.isolated).toEqual(lone.map(n => n.id))
      const graphBottom = Math.max(layout.positions.get('a')!.y, layout.positions.get('b')!.y)
      const ys = new Set(lone.map(n => layout.positions.get(n.id)!.y))
      expect(Math.min(...ys)).toBeGreaterThan(graphBottom)
      // Rows across the width, not a column
      expect(ys.size).toBeLessThan(lone.length / 2)
    })

    it('keeps 32 services with one call near the card width', () => {
      const many = Array.from({ length: 32 }, (_, i) => ({ id: `service-${i}` }))
      const layout = layoutMap(many, [{ source: 'service-0', target: 'service-1' }], 1200)
      expect(layout.width).toBe(1200)
      expect(layout.height).toBeLessThan(800)
    })

    it('copes with 50 services and 150 calls', () => {
      const many = Array.from({ length: 50 }, (_, i) => ({ id: `s${i}`, kind: i % 10 === 9 ? 'database' : 'service' }))
      const calls = Array.from({ length: 150 }, (_, i) => ({ source: `s${(i * 7) % 50}`, target: `s${(i * 13 + 1) % 50}` }))
      const layout = layoutMap(many, calls, 1200)
      expect(layout.positions.size).toBe(50)
      for (const n of many) expect(Number.isFinite(layout.positions.get(n.id)!.x)).toBe(true)
    })
  })
})
