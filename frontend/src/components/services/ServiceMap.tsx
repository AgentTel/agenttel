import { useId, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent, type ReactNode, type Ref } from 'react'
import { X } from 'lucide-react'
import type { TopologyEdge, TopologyNode } from '@/api/client'
import { formatMs, formatPercent, formatRequests, formatSince, formatWhen } from '@/lib/format'
import { cn } from '@/lib/utils'
import { Button, Card, IconButton, STATUS_LABEL, StatusPill, type StatusWord } from '@/ui'
import { curvePath, edgeKey, layoutMap, offsetRoute, routeCurve, twoWayOffsets, VERTICAL_UNDER_PX } from './serviceMapLayout'

/** The side panel sits beside the map from this card width; under it, below. */
const PANEL_BESIDE_PX = 760
const PANEL_PX = 290
const NODE_R = 26
/** Under this fit scale the names get hard to read: offer the actual size. */
const SMALL_SCALE = 0.6
/** Longer names are cut under the node; the full name is in its label and panel. */
const NAME_MAX = 18

const KIND: Record<string, string> = { database: 'Database', messaging: 'Queue', external: 'External API' }

/** A service's ring: its status from SLOs; no SLO and unknown stay neutral. */
const RING: Record<string, { stroke: string; width: number; dash?: string; text: string }> = {
  healthy: { stroke: 'var(--ok)', width: 3, text: 'var(--ok-text)' },
  at_risk: { stroke: 'var(--warn)', width: 3, text: 'var(--warn-text)' },
  breached: { stroke: 'var(--bad)', width: 3, text: 'var(--bad-text)' },
  warming_up: { stroke: 'var(--wu)', width: 3, text: 'var(--wu-text)' },
  stale: { stroke: 'var(--nodata)', width: 2.5, dash: '4 3', text: 'var(--text-3)' },
  no_data: { stroke: 'var(--nodata)', width: 2.5, dash: '4 3', text: 'var(--text-3)' },
}
const NEUTRAL = { stroke: 'var(--line-strong)', width: 2, text: 'var(--text-3)' }

const isService = (n: TopologyNode) => !n.kind || n.kind === 'service'
const isStatus = (s: string): s is StatusWord => s in STATUS_LABEL

/** The line under a node's name: its status word, or what kind of thing it is. */
export function nodeCaption(n: TopologyNode): string {
  if (!isService(n)) return KIND[n.kind ?? ''] ?? 'Dependency'
  return isStatus(n.status) ? STATUS_LABEL[n.status] : 'No status'
}

/** "payments-provider-…": a name short enough to sit under a node. */
export function shortName(name: string): string {
  return name.length > NAME_MAX ? `${name.slice(0, NAME_MAX - 1)}…` : name
}

/** How an edge is known: seen in the last 10 minutes, declared by the SDK, or seen before that. */
export type EdgeState = 'seen' | 'declared' | 'stale'
export const edgeState = (e: TopologyEdge): EdgeState => (e.seen ? 'seen' : e.declared ? 'declared' : 'stale')
const DASH: Record<EdgeState, string | undefined> = { seen: undefined, declared: '5 4', stale: '2 3' }

/** Measured edges are the last 10 minutes of traces, whatever the range. */
export function edgeText(e: TopologyEdge): string[] {
  const head = `${e.source} → ${e.target}`
  const state = edgeState(e)
  if (state === 'seen') {
    return [
      head,
      `${formatRequests(e.requests_per_second, e.requests)} · ${formatPercent(e.error_rate)} errors`,
      `P50 ${formatMs(e.p50_latency_ms)} · P99 ${formatMs(e.p99_latency_ms)}`,
      'Measured from traces, last 10 min',
    ]
  }
  const last = e.last_seen ? [`Last seen ${formatWhen(e.last_seen)}`] : []
  return [head, state === 'declared' ? 'Declared, not seen in the last 10 min' : 'Not seen in the last 10 min', ...last]
}

/** One edge in a node's Calls or Called by list, beside the window it's measured over. */
export function edgeListText(e: TopologyEdge): string {
  const state = edgeState(e)
  if (state === 'seen') return `${formatRequests(e.requests_per_second, e.requests)} · ${formatPercent(e.error_rate)}`
  return state === 'declared' ? 'declared, not seen' : 'not seen'
}

export interface ServiceMapProps {
  /** The nodes to draw: the parent has already applied its filters. */
  nodes: TopologyNode[]
  /** Every edge; those whose ends aren't in `nodes` are left out. */
  edges: TopologyEdge[]
  selected: string | null
  onSelect: (id: string | null) => void
  /** Opens a service's page. */
  onOpen: (service: string) => void
  /** The range the node numbers cover: "Last 1 hour". */
  rangeLabel: string
  /** Offered when the parent's filters hide every node, or every node with calls. */
  onClearFilters?: () => void
}

/**
 * Services as a map: callers before callees, shape for kind, ring for
 * status, names under the nodes. Edges come from traces: solid when
 * seen, dashed when only declared. Click or Enter on a node for its panel.
 */
export function ServiceMap({ nodes, edges, selected, onSelect, onOpen, rangeLabel, onClearFilters }: ServiceMapProps) {
  const rootRef = useRef<HTMLDivElement>(null)
  const mapRef = useRef<HTMLDivElement>(null)
  const [cardWidth, setCardWidth] = useState(0)
  const [hover, setHover] = useState<string | null>(null)
  const [tip, setTip] = useState<{ x: number; y: number; lines: string[] } | null>(null)
  const uid = useId().replace(/[^a-zA-Z0-9]/g, '')

  useLayoutEffect(() => {
    const el = rootRef.current
    if (!el || typeof ResizeObserver === 'undefined') return
    const apply = (w: number) => w > 0 && setCardWidth(w)
    apply(el.getBoundingClientRect().width)
    const ro = new ResizeObserver(entries => apply(entries[0]?.contentRect.width ?? 0))
    ro.observe(el)
    return () => ro.disconnect()
  }, [])

  const ids = useMemo(() => new Set(nodes.map(n => n.id)), [nodes])
  const shown = useMemo(() => edges.filter(e => ids.has(e.source) && ids.has(e.target) && e.source !== e.target), [edges, ids])
  const sel = selected && ids.has(selected) ? nodes.find(n => n.id === selected)! : null
  const beside = !!sel && (cardWidth || 960) >= PANEL_BESIDE_PX
  // The card's full width decides the orientation, so opening the panel never turns the
  // map; the nodes are spaced for the room left beside the panel, so labels stay 12 px
  const fullWidth = Math.max(280, (cardWidth || 960) - 16)
  const vertical = fullWidth < VERTICAL_UNDER_PX
  const boxWidth = fullWidth - (beside ? PANEL_PX : 0)
  const layout = useMemo(() => layoutMap(nodes, shown, boxWidth, vertical), [nodes, shown, boxWidth, vertical])
  const offsets = useMemo(() => twoWayOffsets(shown), [shown])
  const fit = Math.min(1, boxWidth / layout.width)
  const [actual, setActual] = useState(false)
  const scale = actual ? 1 : fit

  const lit = hover ?? null
  const touches = (e: TopologyEdge) => !!lit && (e.source === lit || e.target === lit)
  const near = new Set(lit ? [lit, ...shown.filter(touches).flatMap(e => [e.source, e.target])] : [])

  // One tab stop for the map: the arrow keys move between nodes in reading order, Enter
  // opens a node's panel and moves focus into it, Escape there comes back to the node
  const nodeRefs = useRef(new Map<string, SVGGElement>())
  const panelRef = useRef<HTMLElement>(null)
  const focusPanel = useRef(false)
  const [active, setActive] = useState<string | null>(null)
  const order = useMemo(() => {
    const at = (id: string) => layout.positions.get(id) ?? { x: 0, y: 0 }
    // The graph in reading order, then the grid of nodes with no edges
    const lone = new Set(layout.isolated)
    const graph = nodes
      .map(n => n.id)
      .filter(id => !lone.has(id))
      .sort((a, b) => (layout.vertical ? at(a).y - at(b).y || at(a).x - at(b).x : at(a).x - at(b).x || at(a).y - at(b).y))
    return [...graph, ...layout.isolated]
  }, [nodes, layout])
  const tabStop = sel?.id ?? (active && ids.has(active) ? active : order[0])

  // A pointer selection on a phone opens the panel under the map: bring it into view
  const scrollPanel = useRef(false)
  useLayoutEffect(() => {
    if (sel && focusPanel.current) {
      focusPanel.current = false
      panelRef.current?.focus()
    } else if (sel && scrollPanel.current && !beside) {
      panelRef.current?.scrollIntoView?.({ block: 'nearest' })
    }
    scrollPanel.current = false
  }, [sel, beside])

  const close = () => {
    const id = sel?.id
    onSelect(null)
    if (id) nodeRefs.current.get(id)?.focus()
  }
  const keyOn = (e: KeyboardEvent, id: string) => {
    const i = order.indexOf(id)
    let next: string | undefined
    if (e.key === 'Enter' || e.key === ' ') {
      e.preventDefault()
      if (selected === id) onSelect(null)
      else {
        focusPanel.current = true
        onSelect(id)
      }
      return
    }
    if (e.key === 'Escape' && sel) next = undefined
    else if (e.key === 'ArrowRight' || e.key === 'ArrowDown') next = order[Math.min(i + 1, order.length - 1)]
    else if (e.key === 'ArrowLeft' || e.key === 'ArrowUp') next = order[Math.max(i - 1, 0)]
    else if (e.key === 'Home') next = order[0]
    else if (e.key === 'End') next = order[order.length - 1]
    else return
    e.preventDefault()
    if (e.key === 'Escape') {
      onSelect(null)
      return
    }
    if (next) {
      setActive(next)
      nodeRefs.current.get(next)?.focus()
    }
  }

  const mapCard = (
    <Card padding="none" className="overflow-hidden">
      <div className={cn('grid', beside ? 'grid-cols-[minmax(0,1fr)_290px]' : 'grid-cols-1')}>
        <div ref={mapRef} className="relative min-w-0 overflow-x-auto px-2 pt-1">
          <svg
            role="group"
            aria-label={`Service map, ${nodes.length} nodes, ${shown.length} calls`}
            viewBox={`0 0 ${layout.width} ${layout.height}`}
            width={Math.round(layout.width * scale)}
            height={Math.round(layout.height * scale)}
            data-orientation={layout.vertical ? 'vertical' : 'horizontal'}
            className="block max-w-none"
            onMouseLeave={() => setTip(null)}
          >
            <defs>
              {(['base', 'lit'] as const).map(k => (
                <marker key={k} id={`${uid}-${k}`} viewBox="0 0 10 10" refX="9" refY="5" markerWidth="9" markerHeight="9" markerUnits="userSpaceOnUse" orient="auto-start-reverse">
                  <path d="M0,1 L10,5 L0,9 z" fill={k === 'lit' ? 'var(--accent)' : 'var(--text-3)'} />
                </marker>
              ))}
            </defs>
            {shown.map(e => {
              // Through a point in each layer it crosses, so it bends around nodes, not through them
              const route = layout.routes.get(edgeKey(e)) ?? [layout.positions.get(e.source)!, layout.positions.get(e.target)!]
              // A two-way call's lines sit to either side, so each keeps its own hover
              const bowed = offsetRoute(route, layout.vertical, offsets.get(edgeKey(e)) ?? 0)
              const d = curvePath(routeCurve(bowed, layout.vertical, NODE_R, NODE_R + 2))
              const on = touches(e)
              const width = e.seen ? 1.3 + Math.min(2.4, Math.log10(e.requests_per_second + 1) * 1.2) : 1.6
              return (
                <g
                  key={`${e.source}->${e.target}`}
                  data-edge={`${e.source}->${e.target}`}
                  data-seen={e.seen}
                  data-state={edgeState(e)}
                  opacity={lit && !on ? 0.2 : 1}
                  onMouseMove={ev => {
                    const el = mapRef.current
                    const box = el?.getBoundingClientRect()
                    // The tooltip sits in the scrolling box: count what's scrolled out of view
                    setTip({
                      x: ev.clientX - (box?.left ?? 0) + (el?.scrollLeft ?? 0),
                      y: ev.clientY - (box?.top ?? 0) + (el?.scrollTop ?? 0),
                      lines: edgeText(e),
                    })
                  }}
                  onMouseLeave={() => setTip(null)}
                >
                  <path d={d} fill="none" stroke={on ? 'var(--accent)' : 'var(--text-3)'} strokeOpacity={on ? 1 : e.seen ? 0.7 : 0.55} strokeWidth={width} strokeDasharray={DASH[edgeState(e)]} markerEnd={`url(#${uid}-${on ? 'lit' : 'base'})`} />
                  <path d={d} fill="none" stroke="transparent" strokeWidth={14} pointerEvents="stroke" className="cursor-pointer" />
                  <title>{edgeText(e).join('. ')}</title>
                </g>
              )
            })}
            {nodes.map(n => {
              const p = layout.positions.get(n.id)!
              const ring = isService(n) ? (RING[n.status] ?? NEUTRAL) : NEUTRAL
              const caption = nodeCaption(n)
              return (
                <g
                  key={n.id}
                  ref={el => {
                    if (el) nodeRefs.current.set(n.id, el)
                    else nodeRefs.current.delete(n.id)
                  }}
                  role="button"
                  tabIndex={n.id === tabStop ? 0 : -1}
                  aria-label={`${n.id}, ${caption}`}
                  aria-pressed={selected === n.id}
                  data-status={isService(n) ? n.status : n.kind}
                  transform={`translate(${p.x},${p.y})`}
                  opacity={lit && !near.has(n.id) ? 0.3 : 1}
                  className="group cursor-pointer outline-none"
                  onClick={() => {
                    scrollPanel.current = selected !== n.id
                    onSelect(selected === n.id ? null : n.id)
                  }}
                  onKeyDown={e => keyOn(e, n.id)}
                  onMouseEnter={() => setHover(n.id)}
                  onMouseLeave={() => setHover(null)}
                  onFocus={() => {
                    setHover(n.id)
                    setActive(n.id)
                  }}
                  onBlur={() => setHover(null)}
                >
                  <title>{n.id}</title>
                  <circle r={NODE_R + 1} fill="none" stroke="var(--accent)" strokeWidth={2} className={cn('opacity-0 group-focus-visible:opacity-100', selected === n.id && 'opacity-100')} />
                  <NodeShape node={n} ring={ring} />
                  <text y={38} textAnchor="middle" fontSize={12} fontWeight={500} fill="var(--text)" stroke="var(--surface)" strokeWidth={4} strokeLinejoin="round" paintOrder="stroke">
                    {shortName(n.id)}
                  </text>
                  <text y={52} textAnchor="middle" fontSize={11} fill={isService(n) ? ring.text : 'var(--text-3)'} stroke="var(--surface)" strokeWidth={4} strokeLinejoin="round" paintOrder="stroke">
                    {caption}
                  </text>
                </g>
              )
            })}
          </svg>
          {tip && (
            <div role="tooltip" className="pointer-events-none absolute z-10 max-w-[280px] rounded-lg border border-line bg-surface px-2.5 py-1.5 text-xs text-text-2 shadow-pop" style={{ left: tip.x + 12, top: tip.y + 12 }}>
              <b className="font-medium text-text">{tip.lines[0]}</b>
              {tip.lines.slice(1).map(l => <div key={l}>{l}</div>)}
            </div>
          )}
        </div>
        {sel && (
          <Panel
            node={sel}
            edges={shown}
            nodes={nodes}
            beside={beside}
            rangeLabel={rangeLabel}
            panelRef={panelRef}
            onClose={close}
            onSelect={onSelect}
            onOpen={onOpen}
          />
        )}
      </div>
      <Legend stale={shown.some(e => edgeState(e) === 'stale')}>
        {fit < SMALL_SCALE && (
          <Button size="sm" variant="ghost" aria-pressed={actual} onClick={() => setActual(a => !a)} className="ml-auto">
            {actual ? 'Fit to width' : 'Actual size'}
          </Button>
        )}
      </Legend>
    </Card>
  )

  // One wrapper whatever shows, so the width is measured from the first render
  return (
    <div ref={rootRef} className="min-w-0">
      {!nodes.length ? (
        <Card className="grid justify-items-center gap-3 text-center text-[13px] text-text-3">
          <p>No services match these filters.</p>
          {onClearFilters && <Button onClick={onClearFilters}>Clear filters</Button>}
        </Card>
      ) : !shown.length ? (
        <NoEdges
          nodes={nodes}
          onOpen={onOpen}
          // Calls exist, but the filters leave none of them on the map
          filtered={edges.some(e => e.source !== e.target)}
          onClearFilters={onClearFilters}
        />
      ) : (
        mapCard
      )}
    </div>
  )
}

function NodeShape({ node, ring }: { node: TopologyNode; ring: { stroke: string; width: number; dash?: string } }) {
  const shape = { fill: 'var(--surface-2)', stroke: 'var(--line-strong)', strokeWidth: 1.5 }
  const glyph = { fill: 'none', stroke: 'var(--text-2)', strokeWidth: 1.6, strokeLinecap: 'round' as const, strokeLinejoin: 'round' as const }
  switch (node.kind) {
    case 'database':
      return <path {...shape} d="M-15,-11 a15,5.5 0 0,0 30,0 a15,5.5 0 0,0 -30,0 v22 a15,5.5 0 0,0 30,0 v-22" />
    case 'messaging':
      return (
        <>
          <rect {...shape} x={-21} y={-13} width={42} height={26} rx={6} />
          <path {...glyph} d="M-10,-5 v10 M-3,-5 v10 M4,-5 v10 M11,-5 v10" />
        </>
      )
    case 'external':
      return (
        <>
          <rect {...shape} x={-14} y={-14} width={28} height={28} rx={5} transform="rotate(45)" />
          <path {...glyph} d="M-4,4 L5,-5 M-1,-5 h6 v6" />
        </>
      )
    default:
      return (
        <>
          <circle r={20} fill="var(--surface)" stroke={ring.stroke} strokeWidth={ring.width} strokeDasharray={ring.dash} />
          <rect {...glyph} x={-7} y={-7} width={14} height={5.5} rx={1.2} />
          <rect {...glyph} x={-7} y={1.5} width={14} height={5.5} rx={1.2} />
        </>
      )
  }
}

function Panel({
  node,
  nodes,
  edges,
  beside,
  rangeLabel,
  panelRef,
  onClose,
  onSelect,
  onOpen,
}: {
  node: TopologyNode
  nodes: TopologyNode[]
  edges: TopologyEdge[]
  beside: boolean
  rangeLabel: string
  panelRef: Ref<HTMLElement>
  onClose: () => void
  onSelect: (id: string | null) => void
  onOpen: (service: string) => void
}) {
  const byId = new Map(nodes.map(n => [n.id, n]))
  const calls = edges.filter(e => e.source === node.id)
  const calledBy = edges.filter(e => e.target === node.id)
  const list = (items: TopologyEdge[], dir: 'out' | 'in') =>
    items.length ? (
      <ul className="text-[12.5px]">
        {items.map(e => {
          const other = dir === 'out' ? e.target : e.source
          const svc = byId.get(other)
          const go = () => (svc && isService(svc) ? onOpen(other) : onSelect(other))
          return (
            <li key={`${e.source}->${e.target}`} className="flex justify-between gap-2 py-[3px] text-text-2">
              <button type="button" onClick={go} className="truncate text-left text-accent-text hover:underline focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-0 focus-visible:outline-accent">
                {other}
              </button>
              <span className="whitespace-nowrap tabular-nums text-text-3">
                {edgeListText(e)}
              </span>
            </li>
          )
        })}
      </ul>
    ) : (
      <p className="text-[12.5px] text-text-3">None seen.</p>
    )

  return (
    <section
      ref={panelRef}
      tabIndex={-1}
      aria-label={`${node.id} summary`}
      onKeyDown={e => {
        if (e.key === 'Escape') {
          e.preventDefault()
          onClose()
        }
      }}
      className={cn(
        'grid content-start gap-2 px-3.5 py-3 text-[13px] focus:outline-none',
        beside ? 'border-l border-line' : 'border-t border-line',
      )}
    >
      <div className="flex items-center justify-between gap-2">
        <b className="truncate text-[15px] font-semibold text-text">{node.id}</b>
        <IconButton size="sm" label="Close" icon={<X aria-hidden="true" className="h-3.5 w-3.5" />} onClick={onClose} />
      </div>
      {isService(node) ? (
        <>
          <div className="flex flex-wrap items-center gap-2">
            <StatusPill status={isStatus(node.status) ? node.status : 'no_data'} />
            {node.status_since && <span className="text-xs text-text-3">{formatSince(node.status_since)}</span>}
          </div>
          <dl className="grid grid-cols-[max-content_minmax(0,1fr)] gap-x-3 gap-y-[3px] text-[12.5px]">
            <Row label="Requests">{formatRequests(node.requests_per_second, node.requests)}</Row>
            <Row label="Errors">{node.requests_per_second ? formatPercent(node.error_rate) : '—'}</Row>
            <Row label="P99">{node.requests_per_second ? formatMs(node.p99_latency_ms) : '—'}</Row>
          </dl>
          <p className="text-xs text-text-3">{rangeLabel}</p>
        </>
      ) : (
        <>
          <p className="text-xs text-text-3">{KIND[node.kind ?? ''] ?? 'Dependency'} · seen from its callers&apos; client spans</p>
          <p className="text-[12.5px] text-text-2">
            Databases, queues and external APIs have no SLOs of their own; these numbers are what their callers saw.
          </p>
        </>
      )}
      {/* Calls are measured over the last 10 minutes of traces, not the range above */}
      <h3 className="mt-0.5 text-xs font-medium text-text-3">Calls · last 10 min</h3>
      {list(calls, 'out')}
      <h3 className="mt-0.5 text-xs font-medium text-text-3">Called by · last 10 min</h3>
      {list(calledBy, 'in')}
      {isService(node) && (
        <Button variant="primary" onClick={() => onOpen(node.id)} className="mt-1 justify-self-start">
          Open service page
        </Button>
      )}
    </section>
  )
}

function Row({ label, children }: { label: string; children: ReactNode }) {
  return (
    <>
      <dt className="text-text-3">{label}</dt>
      <dd className="tabular-nums text-text">{children}</dd>
    </>
  )
}

function Legend({ stale, children }: { stale: boolean; children?: ReactNode }) {
  const shape = { fill: 'var(--surface-2)', stroke: 'var(--line-strong)', strokeWidth: 1.3 }
  const item = (svg: ReactNode, text: string) => (
    <span className="inline-flex items-center gap-1">
      <svg viewBox="0 0 22 16" aria-hidden="true" className="h-4 w-[22px]">{svg}</svg>
      {text}
    </span>
  )
  return (
    <div className="flex flex-wrap items-center gap-x-4 gap-y-1.5 border-t border-line px-4 pb-3 pt-2.5 text-xs text-text-2">
      {item(<circle cx={11} cy={8} r={6} fill="var(--surface)" stroke="var(--ok)" strokeWidth={2.5} />, 'Service, ring = status')}
      {item(<path {...shape} d="M5,4 a6,2.2 0 0,0 12,0 a6,2.2 0 0,0 -12,0 v8 a6,2.2 0 0,0 12,0 v-8" />, 'Database')}
      {item(<rect {...shape} x={3} y={3} width={16} height={10} rx={3} />, 'Queue')}
      {item(<rect {...shape} x={5} y={2} width={12} height={12} rx={3} transform="rotate(45 11 8)" />, 'External API')}
      {item(<line x1={2} y1={8} x2={20} y2={8} stroke="var(--text-3)" strokeWidth={2} />, 'Seen in traces in the last 10 min, width = requests/s')}
      {item(<line x1={2} y1={8} x2={20} y2={8} stroke="var(--text-3)" strokeWidth={1.6} strokeDasharray={DASH.declared} />, 'Declared, not seen in the last 10 min')}
      {stale &&
        item(<line x1={2} y1={8} x2={20} y2={8} stroke="var(--text-3)" strokeWidth={1.6} strokeDasharray={DASH.stale} />, 'Seen before, not in the last 10 min')}
      {children}
    </div>
  )
}

/** Nothing to connect: say why in the user's terms, and still list the services. */
function NoEdges({
  nodes,
  onOpen,
  filtered,
  onClearFilters,
}: {
  nodes: TopologyNode[]
  onOpen: (service: string) => void
  filtered: boolean
  onClearFilters?: () => void
}) {
  const services = nodes.filter(isService)
  return (
    <Card className="grid gap-3">
      {filtered ? (
        <div className="flex flex-wrap items-center justify-between gap-3">
          <div>
            <p className="text-[13px] font-semibold text-text">The filters hide every service with calls</p>
            <p className="mt-1 text-[13px] text-text-2">None of the services shown call each other. Clear the filters to see the map.</p>
          </div>
          {onClearFilters && <Button onClick={onClearFilters}>Clear filters</Button>}
        </div>
      ) : (
        <div>
          <p className="text-[13px] font-semibold text-text">No calls between services seen yet</p>
          <p className="mt-1 max-w-[70ch] text-[13px] text-text-2">
            Edges appear when one trace crosses services. Each service&apos;s OpenTelemetry SDK has to pass trace context (the
            W3C <code className="font-mono text-xs">traceparent</code> header) on outgoing calls, and record client spans for
            databases and external APIs. Until then each request arrives as one span, so the map can only show the services
            themselves.
          </p>
        </div>
      )}
      <ul aria-label="Services" className="flex flex-wrap gap-2.5">
        {services.map(n => (
          <li key={n.id}>
            <button
              type="button"
              onClick={() => onOpen(n.id)}
              className="inline-flex items-center gap-2 rounded-full border border-line bg-surface py-1 pl-2 pr-3 text-[13px] text-text hover:bg-surface-2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-0 focus-visible:outline-accent"
            >
              <StatusPill status={isStatus(n.status) ? n.status : 'no_data'} />
              {n.id}
            </button>
          </li>
        ))}
      </ul>
    </Card>
  )
}
