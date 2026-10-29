/**
 * Where each node of the service map sits: a layered layout, callers before the
 * services they call, so a request reads left to right (top to bottom on a phone,
 * decision M5-5). Pure, so the rules are unit-tested.
 *
 *   cycles ──▶ broken by depth-first search (a back edge doesn't push a layer)
 *   layers ──▶ longest path from a node nothing calls; databases, queues and
 *              external APIs go after every service (they only answer calls)
 *   long   ──▶ an edge that crosses layers gets a point in each one it crosses
 *              (a dummy node), so it bends around the nodes instead of through them
 *   order  ──▶ a few barycentre sweeps over nodes and dummies, so edges cross less
 *   draw   ──▶ each edge a smooth curve through its route, level as it leaves a
 *              node and as it reaches one
 */

export interface LayoutNode {
  id: string
  /** 'service', or 'database', 'messaging', 'external' for what sends no spans. */
  kind?: string | null
}

export interface LayoutEdge {
  source: string
  target: string
}

export interface Point {
  x: number
  y: number
}

export interface MapLayout {
  /** Node centres, in SVG px. */
  positions: Map<string, Point>
  /**
   * Each edge's route by edgeKey: the source's centre, a point in each layer the
   * edge crosses, then the target's centre.
   */
  routes: Map<string, Point[]>
  /** Nodes with no edges, in the compact grid under the graph, in reading order. */
  isolated: string[]
  width: number
  height: number
  vertical: boolean
  layers: number
}

/** Under this container width the map draws top to bottom. */
export const VERTICAL_UNDER_PX = 560
/** Room for a 12 px name under a node, side by side. */
const MIN_COL_GAP = 150
const MIN_ROW_GAP_VERTICAL = 120
const ROW_GAP = 96
const LAYER_GAP_VERTICAL = 116
const PAD_X = 70
const PAD_TOP = 34
/** The name and the status word sit under the node. */
const PAD_BOTTOM = 64
/** The grid of nodes with no edges: a name's width apart, a row per node height. */
const GRID_GAP_X = 140
const GRID_GAP_Y = 92
/** How far a two-way call's curves sit to either side, so each keeps its own line. */
export const TWO_WAY_BOW = 9

const isInfra = (n: LayoutNode) => !!n.kind && n.kind !== 'service'
const DUMMY = '\u0000'

export const edgeKey = (e: LayoutEdge) => `${e.source}->${e.target}`

/** What a node takes up around its centre, its name and status word included. */
export const NODE_BOX = { left: -60, right: 60, top: -28, bottom: 58 }

export function assignLayers(nodes: LayoutNode[], edges: LayoutEdge[]): Map<string, number> {
  const ids = new Set(nodes.map(n => n.id))
  const out = new Map<string, string[]>()
  for (const n of nodes) out.set(n.id, [])
  for (const e of edges) {
    if (ids.has(e.source) && ids.has(e.target) && e.source !== e.target) out.get(e.source)!.push(e.target)
  }

  // Depth-first search marks the edges that close a cycle; the rest form a DAG
  const state = new Map<string, 1 | 2>()
  const dag = new Map<string, string[]>(nodes.map(n => [n.id, []]))
  const visit = (start: string) => {
    const stack: [string, number][] = [[start, 0]]
    state.set(start, 1)
    while (stack.length) {
      const top = stack[stack.length - 1]!
      const [id, i] = top
      const next = out.get(id)![i]
      if (next === undefined) {
        state.set(id, 2)
        stack.pop()
        continue
      }
      top[1] = i + 1
      if (state.get(next) === 1) continue // back edge: closes a cycle
      dag.get(id)!.push(next)
      if (!state.has(next)) {
        state.set(next, 1)
        stack.push([next, 0])
      }
    }
  }
  for (const n of nodes) if (!state.has(n.id)) visit(n.id)

  // Longest path from the roots, in topological order
  const indeg = new Map<string, number>(nodes.map(n => [n.id, 0]))
  for (const targets of dag.values()) for (const t of targets) indeg.set(t, indeg.get(t)! + 1)
  const layer = new Map<string, number>(nodes.map(n => [n.id, 0]))
  const queue = nodes.filter(n => indeg.get(n.id) === 0).map(n => n.id)
  while (queue.length) {
    const id = queue.shift()!
    for (const t of dag.get(id)!) {
      layer.set(t, Math.max(layer.get(t)!, layer.get(id)! + 1))
      indeg.set(t, indeg.get(t)! - 1)
      if (indeg.get(t) === 0) queue.push(t)
    }
  }

  // Infrastructure after every service
  const services = nodes.filter(n => !isInfra(n))
  if (services.length) {
    const last = Math.max(...services.map(n => layer.get(n.id)!))
    for (const n of nodes) if (isInfra(n)) layer.set(n.id, Math.max(layer.get(n.id)!, last + 1))
  }
  return layer
}

/** Each layer's node ids, in the order that crosses fewest edges (a few sweeps). */
export function orderLayers(nodes: LayoutNode[], edges: LayoutEdge[], layer: Map<string, number>): string[][] {
  const count = nodes.length ? Math.max(...nodes.map(n => layer.get(n.id) ?? 0)) + 1 : 0
  const rows: string[][] = Array.from({ length: count }, () => [])
  for (const n of nodes) rows[layer.get(n.id) ?? 0]!.push(n.id)

  const neighbours = new Map<string, string[]>(nodes.map(n => [n.id, []]))
  for (const e of edges) {
    if (!neighbours.has(e.source) || !neighbours.has(e.target)) continue
    neighbours.get(e.source)!.push(e.target)
    neighbours.get(e.target)!.push(e.source)
  }
  const position = new Map<string, number>()
  const index = () => rows.forEach(row => row.forEach((id, i) => position.set(id, i)))
  index()

  const sweep = (from: number, to: number, step: number) => {
    for (let l = from; l !== to; l += step) {
      const fixed = new Set(rows[l - step] ?? [])
      const centre = (id: string) => {
        const ps = neighbours.get(id)!.filter(n => fixed.has(n)).map(n => position.get(n)!)
        return ps.length ? ps.reduce((a, b) => a + b, 0) / ps.length : position.get(id)!
      }
      rows[l]!.sort((a, b) => centre(a) - centre(b) || a.localeCompare(b))
      rows[l]!.forEach((id, i) => position.set(id, i))
    }
  }
  // One layer or none: nothing to order against
  if (count < 2) return rows
  for (let i = 0; i < 4; i++) {
    sweep(1, count, 1)
    sweep(count - 2, -1, -1)
  }
  return rows
}

/**
 * A dummy node in each layer an edge crosses, chained in the edge's direction (a back
 * edge from a cycle runs right to left through its own dummies).
 */
function withDummies(nodes: LayoutNode[], edges: LayoutEdge[], layer: Map<string, number>) {
  const allNodes = [...nodes]
  const allEdges: LayoutEdge[] = []
  const allLayers = new Map(layer)
  const chains = new Map<string, string[]>()
  for (const e of edges) {
    const from = layer.get(e.source)
    const to = layer.get(e.target)
    if (from === undefined || to === undefined || e.source === e.target) continue
    const step = to > from ? 1 : -1
    const chain: string[] = []
    // Same layer or the next one: nothing in between
    for (let l = from + step; from !== to && l !== to; l += step) {
      const id = `${DUMMY}${edgeKey(e)}${DUMMY}${l}`
      chain.push(id)
      allNodes.push({ id, kind: 'service' })
      allLayers.set(id, l)
    }
    chains.set(edgeKey(e), chain)
    const path = [e.source, ...chain, e.target]
    for (let i = 1; i < path.length; i++) allEdges.push({ source: path[i - 1]!, target: path[i]! })
  }
  return { nodes: allNodes, edges: allEdges, layer: allLayers, chains }
}

/**
 * Node positions and edge routes for a container `width` px wide. Nodes with no edges
 * go in a compact grid under the graph. Top to bottom under 560 px unless `vertical`
 * says otherwise (the map decides it from its full width, so the side panel opening
 * doesn't turn it).
 */
export function layoutMap(nodes: LayoutNode[], edges: LayoutEdge[], width: number, vertical = width < VERTICAL_UNDER_PX): MapLayout {
  const ids = new Set(nodes.map(n => n.id))
  const valid = edges.filter(e => e.source !== e.target && ids.has(e.source) && ids.has(e.target))
  const linked = new Set(valid.flatMap(e => [e.source, e.target]))
  const graph = nodes.filter(n => linked.has(n.id))
  const isolated = nodes.filter(n => !linked.has(n.id)).map(n => n.id)

  const aug = withDummies(graph, valid, assignLayers(graph, valid))
  const rows = orderLayers(aug.nodes, aug.edges, aug.layer)
  const layers = rows.length
  const widest = Math.max(1, ...rows.map(r => r.length))
  const all = new Map<string, Point>()
  let w = Math.max(width, 2 * PAD_X)
  let h = 0

  if (layers && !vertical) {
    const colGap = layers > 1 ? Math.max(MIN_COL_GAP, (width - 2 * PAD_X) / (layers - 1)) : 0
    w = layers > 1 ? Math.max(width, 2 * PAD_X + colGap * (layers - 1)) : w
    h = PAD_TOP + (widest - 1) * ROW_GAP + PAD_BOTTOM
    rows.forEach((row, l) => {
      // Each layer centred on the tallest one
      const top = PAD_TOP + ((widest - row.length) * ROW_GAP) / 2
      const x = layers > 1 ? PAD_X + l * colGap : w / 2
      row.forEach((id, i) => all.set(id, { x, y: top + i * ROW_GAP }))
    })
  } else if (layers) {
    const gap = widest > 1 ? Math.max(MIN_ROW_GAP_VERTICAL, (width - 2 * PAD_X) / (widest - 1)) : 0
    w = widest > 1 ? Math.max(width, 2 * PAD_X + gap * (widest - 1)) : w
    h = PAD_TOP + (layers - 1) * LAYER_GAP_VERTICAL + PAD_BOTTOM
    rows.forEach((row, l) => {
      const left = (w - (row.length - 1) * gap) / 2
      row.forEach((id, i) => all.set(id, { x: left + i * gap, y: PAD_TOP + l * LAYER_GAP_VERTICAL }))
    })
  }

  // The rest in rows across the width, not one tall column
  if (isolated.length) {
    const perRow = Math.max(1, Math.min(isolated.length, Math.floor((w - 2 * PAD_X) / GRID_GAP_X) + 1))
    const gap = perRow > 1 ? (w - 2 * PAD_X) / (perRow - 1) : 0
    const top = h + PAD_TOP
    isolated.forEach((id, i) => {
      const col = i % perRow
      all.set(id, { x: perRow > 1 ? PAD_X + col * gap : w / 2, y: top + Math.floor(i / perRow) * GRID_GAP_Y })
    })
    h = top + (Math.ceil(isolated.length / perRow) - 1) * GRID_GAP_Y + PAD_BOTTOM
  }

  const positions = new Map(nodes.map(n => [n.id, all.get(n.id)!]))
  const routes = new Map<string, Point[]>()
  for (const e of valid) {
    const chain = aug.chains.get(edgeKey(e))
    if (!chain) continue
    routes.set(edgeKey(e), [e.source, ...chain, e.target].map(id => all.get(id)!))
  }
  return { positions, routes, isolated, width: w, height: h, vertical, layers }
}

/**
 * How far each edge's route is moved to one side: A → B and B → A get opposite sides,
 * so the two calls stay two lines with their own hover and dashes.
 */
export function twoWayOffsets(edges: LayoutEdge[]): Map<string, number> {
  const keys = new Set(edges.map(edgeKey))
  const out = new Map<string, number>()
  for (const e of edges) {
    if (e.source === e.target || !keys.has(edgeKey({ source: e.target, target: e.source }))) continue
    out.set(edgeKey(e), e.source < e.target ? TWO_WAY_BOW : -TWO_WAY_BOW)
  }
  return out
}

/** A route moved `offset` px across the direction it runs. */
export function offsetRoute(route: Point[], vertical: boolean, offset: number): Point[] {
  if (!offset) return route
  return route.map(p => (vertical ? { x: p.x + offset, y: p.y } : { x: p.x, y: p.y + offset }))
}

/** One cubic Bézier piece: from `a` to `b` with control points `c1` and `c2`. */
export interface CurvePiece {
  a: Point
  c1: Point
  c2: Point
  b: Point
}

/**
 * A route as Bézier pieces, level where it leaves and reaches each point (vertical in
 * the top-to-bottom layout), so it runs smoothly through its dummies. The ends are
 * pulled back `trim` px so the line stops at a node's edge. Two nodes in one layer
 * are joined by a loop out to the side, past the nodes between them.
 */
export function routeCurve(route: Point[], vertical: boolean, trim = 0, endTrim = trim): CurvePiece[] {
  if (route.length < 2) return []
  const pts = route.map(p => ({ ...p }))
  const along = (p: Point) => (vertical ? p.y : p.x)
  const first = pts[0]!
  const last = pts[pts.length - 1]!
  const sameLayer = pts.length === 2 && Math.abs(along(first) - along(last)) < 1
  if (sameLayer) {
    const bulge = 90
    const a = vertical ? { x: first.x, y: first.y + trim } : { x: first.x + trim, y: first.y }
    const b = vertical ? { x: last.x, y: last.y + endTrim } : { x: last.x + endTrim, y: last.y }
    return [
      vertical
        ? { a, c1: { x: a.x, y: a.y + bulge }, c2: { x: b.x, y: b.y + bulge }, b }
        : { a, c1: { x: a.x + bulge, y: a.y }, c2: { x: b.x + bulge, y: b.y }, b },
    ]
  }
  const dirStart = Math.sign(along(pts[1]!) - along(first)) || 1
  const dirEnd = Math.sign(along(last) - along(pts[pts.length - 2]!)) || 1
  if (vertical) {
    first.y += dirStart * trim
    last.y -= dirEnd * endTrim
  } else {
    first.x += dirStart * trim
    last.x -= dirEnd * endTrim
  }
  const pieces: CurvePiece[] = []
  for (let i = 1; i < pts.length; i++) {
    const a = pts[i - 1]!
    const b = pts[i]!
    const half = vertical ? (b.y - a.y) / 2 : (b.x - a.x) / 2
    pieces.push(
      vertical
        ? { a, c1: { x: a.x, y: a.y + half }, c2: { x: b.x, y: b.y - half }, b }
        : { a, c1: { x: a.x + half, y: a.y }, c2: { x: b.x - half, y: b.y }, b },
    )
  }
  return pieces
}

/** The SVG path for a route's pieces. */
export function curvePath(pieces: CurvePiece[]): string {
  if (!pieces.length) return ''
  const f = (p: Point) => `${p.x.toFixed(1)},${p.y.toFixed(1)}`
  return `M${f(pieces[0]!.a)}` + pieces.map(p => `C${f(p.c1)} ${f(p.c2)} ${f(p.b)}`).join('')
}
