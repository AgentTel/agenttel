import { useId, useLayoutEffect, useMemo, useRef, useState, type KeyboardEvent, type ReactNode, type Ref } from 'react'
import { X } from 'lucide-react'
import type { TopologyEdge, TopologyNode } from '@/api/client'
import { formatMs, formatPercent, formatRate, formatSince, formatWhen } from '@/lib/format'
import { cn } from '@/lib/utils'
import { Button, Card, IconButton, STATUS_LABEL, StatusPill, type StatusWord } from '@/ui'
import { curvePath, edgeKey, layoutMap, routeCurve } from './serviceMapLayout'

/** The side panel sits beside the map from this card width; under it, below. */
const PANEL_BESIDE_PX = 760
const PANEL_PX = 290
const NODE_R = 26

const KIND: Record<string, string> = { database: 'Database', messaging: 'Queue', external: 'External API' }

/** A service's ring: its status from SLOs; no SLO and unknown stay neutral (DS1). */
const RING: Record<string, { stroke: string; width: number; dash?: string; text: string }> = {
  healthy: { stroke: 'var(--ok)', width: 3, text: 'var(--ok-text)' },
  at_risk: { stroke: 'var(--warn)', width: 3, text: 'var(--warn-text)' },
  breached: { stroke: 'var(--bad)', width: 3, text: 'var(--bad-text)' },
  warming_up: { stroke: 'var(--wu)', width: 3, text: 'var(--wu-text)' },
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

/** Measured edges are the last 10 minutes of traces (#246), whatever the range. */
export function edgeText(e: TopologyEdge): string[] {
  const head = `${e.source} → ${e.target}`
  if (e.seen) {
    return [
      head,
      `${formatRate(e.requests_per_second)} · ${formatPercent(e.error_rate)} errors`,
      `P50 ${formatMs(e.p50_latency_ms)} · P99 ${formatMs(e.p99_latency_ms)}`,
      'Measured from traces, last 10 min',
    ]
  }
  const last = e.last_seen ? `Last seen in traces ${formatWhen(e.last_seen)}` : null
  return [head, e.declared ? 'Declared by the SDK, not seen in traces' : 'Not seen in traces in the last 10 min', ...(last ? [last] : [])]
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
}

/**
 * Services as a map (mock 5, DS3): callers before callees, shape for kind, ring for
 * status, names under the nodes. Edges come from traces (#223, #246): solid when
 * seen, dashed when only declared. Click or Enter on a node for its panel.
 */
export function ServiceMap({ nodes, edges, selected, onSelect, onOpen, rangeLabel }: ServiceMapProps) {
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
  const mapWidth = Math.max(280, (cardWidth || 960) - (beside ? PANEL_PX : 0) - 16)
  const layout = useMemo(() => layoutMap(nodes, shown, mapWidth), [nodes, shown, mapWidth])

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
    return [...nodes]
      .map(n => n.id)
      .sort((a, b) => (layout.vertical ? at(a).y - at(b).y || at(a).x - at(b).x : at(a).x - at(b).x || at(a).y - at(b).y))
  }, [nodes, layout])
  const tabStop = sel?.id ?? (active && ids.has(active) ? active : order[0])

  useLayoutEffect(() => {
    if (sel && focusPanel.current) {
      focusPanel.current = false
      panelRef.current?.focus()
    }
  }, [sel])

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
            width={layout.width}
            height={layout.height}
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
              const d = curvePath(routeCurve(route, layout.vertical, NODE_R, NODE_R + 2))
              const on = touches(e)
              const width = e.seen ? 1.3 + Math.min(2.4, Math.log10(e.requests_per_second + 1) * 1.2) : 1.6
              return (
                <g
                  key={`${e.source}->${e.target}`}
                  data-edge={`${e.source}->${e.target}`}
                  data-seen={e.seen}
                  opacity={lit && !on ? 0.2 : 1}
                  onMouseMove={ev => {
                    const box = mapRef.current?.getBoundingClientRect()
                    setTip({ x: ev.clientX - (box?.left ?? 0), y: ev.clientY - (box?.top ?? 0), lines: edgeText(e) })
                  }}
                  onMouseLeave={() => setTip(null)}
                >
                  <path d={d} fill="none" stroke={on ? 'var(--accent)' : 'var(--text-3)'} strokeOpacity={on ? 1 : e.seen ? 0.7 : 0.55} strokeWidth={width} strokeDasharray={e.seen ? undefined : '5 4'} markerEnd={`url(#${uid}-${on ? 'lit' : 'base'})`} />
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
                  onClick={() => onSelect(selected === n.id ? null : n.id)}
                  onKeyDown={e => keyOn(e, n.id)}
                  onMouseEnter={() => setHover(n.id)}
                  onMouseLeave={() => setHover(null)}
                  onFocus={() => {
                    setHover(n.id)
                    setActive(n.id)
                  }}
                  onBlur={() => setHover(null)}
                >
                  <circle r={NODE_R + 1} fill="none" stroke="var(--accent)" strokeWidth={2} className={cn('opacity-0 group-focus-visible:opacity-100', selected === n.id && 'opacity-100')} />
                  <NodeShape node={n} ring={ring} />
                  <text y={38} textAnchor="middle" fontSize={12} fontWeight={500} fill="var(--text)" stroke="var(--surface)" strokeWidth={4} strokeLinejoin="round" paintOrder="stroke">
                    {n.id}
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
      <Legend />
    </Card>
  )

  // One wrapper whatever shows, so the width is measured from the first render
  return (
    <div ref={rootRef} className="min-w-0">
      {!nodes.length ? (
        <Card className="text-center text-[13px] text-text-3">No services match these filters.</Card>
      ) : !shown.length ? (
        <NoEdges nodes={nodes} onOpen={onOpen} />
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
            <li key={other} className="flex justify-between gap-2 py-[3px] text-text-2">
              <button type="button" onClick={go} className="truncate text-left text-accent-text hover:underline focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent">
                {other}
              </button>
              <span className="whitespace-nowrap tabular-nums text-text-3">
                {e.seen ? `${formatRate(e.requests_per_second)} · ${formatPercent(e.error_rate)}` : e.declared ? 'declared' : 'not seen lately'}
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
            <Row label="Requests">{formatRate(node.requests_per_second)}</Row>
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
      <h3 className="mt-0.5 text-xs font-medium text-text-3">Calls</h3>
      {list(calls, 'out')}
      <h3 className="mt-0.5 text-xs font-medium text-text-3">Called by</h3>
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

function Legend() {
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
      {item(<line x1={2} y1={8} x2={20} y2={8} stroke="var(--text-3)" strokeWidth={2} />, 'Seen in traces, width = requests/s')}
      {item(<line x1={2} y1={8} x2={20} y2={8} stroke="var(--text-3)" strokeWidth={1.6} strokeDasharray="4 3" />, 'Declared, not seen')}
    </div>
  )
}

/** Nothing to connect: say why in the user's terms, and still list the services (D15). */
function NoEdges({ nodes, onOpen }: { nodes: TopologyNode[]; onOpen: (service: string) => void }) {
  const services = nodes.filter(isService)
  return (
    <Card className="grid gap-3">
      <div>
        <p className="text-[13px] font-semibold text-text">No calls between services seen yet</p>
        <p className="mt-1 max-w-[70ch] text-[13px] text-text-2">
          Edges appear when one trace crosses services. Each service&apos;s OpenTelemetry SDK has to pass trace context (the
          W3C <code className="font-mono text-xs">traceparent</code> header) on outgoing calls, and record client spans for
          databases and external APIs. Until then each request arrives as one span, so the map can only show the services
          themselves.
        </p>
      </div>
      <ul aria-label="Services" className="flex flex-wrap gap-2.5">
        {services.map(n => (
          <li key={n.id}>
            <button
              type="button"
              onClick={() => onOpen(n.id)}
              className="inline-flex items-center gap-2 rounded-full border border-line bg-surface py-1 pl-2 pr-3 text-[13px] text-text hover:bg-surface-2 focus-visible:outline focus-visible:outline-2 focus-visible:outline-accent"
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
