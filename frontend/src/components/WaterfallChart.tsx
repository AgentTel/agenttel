import { useState, useMemo, useCallback } from 'react'
import type { SpanInfo } from '../api/client'
import { spanIsError } from '../lib/spans'
import { formatMs } from '../lib/format'
import { FRONTEND_MARK, isFrontendService } from '../lib/frontend-service'

export interface WaterfallChartProps {
  spans: SpanInfo[]
}

/**
 * A categorical palette for service names, cycling through distinguishable hues. These
 * mid-tone fills read on the light and the dark surface alike, and they mark a service,
 * not a status, so they stay fixed in both themes. An error span is the bad token.
 */
const SERVICE_COLORS = [
  '#3b82f6', // blue
  '#8b5cf6', // violet
  '#06b6d4', // cyan
  '#10b981', // emerald
  '#f59e0b', // amber
  '#ec4899', // pink
  '#6366f1', // indigo
  '#14b8a6', // teal
  '#f97316', // orange
  '#84cc16', // lime
] as const

const ERROR_COLOR = 'var(--bad)'

interface TreeNode {
  span: SpanInfo
  children: TreeNode[]
  depth: number
}

function buildTree(spans: SpanInfo[]): TreeNode[] {
  const byId = new Map<string, TreeNode>()
  const roots: TreeNode[] = []

  // Create nodes
  for (const span of spans) {
    byId.set(span.span_id ?? span.id, { span, children: [], depth: 0 })
  }

  // Build parent-child relationships
  for (const node of byId.values()) {
    const parentId = node.span.parent_span_id
    if (parentId && byId.has(parentId)) {
      byId.get(parentId)!.children.push(node)
    } else {
      roots.push(node)
    }
  }

  // Assign depths
  function assignDepth(node: TreeNode, depth: number) {
    node.depth = depth
    node.children.sort((a, b) => {
      const aStart = new Date(a.span.start_time).getTime()
      const bStart = new Date(b.span.start_time).getTime()
      return aStart - bStart
    })
    for (const child of node.children) {
      assignDepth(child, depth + 1)
    }
  }
  for (const root of roots) {
    assignDepth(root, 0)
  }

  return roots
}

function flattenTree(roots: TreeNode[]): TreeNode[] {
  const result: TreeNode[] = []
  function walk(node: TreeNode) {
    result.push(node)
    for (const child of node.children) {
      walk(child)
    }
  }
  for (const root of roots) {
    walk(root)
  }
  return result
}

/** Detect if a span transitions from one service to another (service boundary). */
function isServiceBoundary(node: TreeNode, flatNodes: TreeNode[]): boolean {
  const idx = flatNodes.indexOf(node)
  if (idx <= 0) return false
  const prevNode = flatNodes[idx - 1]
  if (!prevNode) return false
  return prevNode.span.service_name !== node.span.service_name
}

export function WaterfallChart({ spans }: WaterfallChartProps) {
  const [hoveredSpan, setHoveredSpan] = useState<string | null>(null)

  const tree = useMemo(() => buildTree(spans), [spans])
  const flatNodes = useMemo(() => flattenTree(tree), [tree])

  // Compute time range across all spans
  const { minTime, maxTime } = useMemo(() => {
    let mn = Infinity
    let mx = -Infinity
    for (const span of spans) {
      const st = new Date(span.start_time).getTime()
      const en = span.end_time ? new Date(span.end_time).getTime() : st + (span.duration_ms || 0)
      if (st < mn) mn = st
      if (en > mx) mx = en
    }
    if (!isFinite(mn)) { mn = 0; mx = 1 }
    if (mx === mn) mx = mn + 1
    return { minTime: mn, maxTime: mx }
  }, [spans])

  const totalDuration = maxTime - minTime

  // Assign colors to services
  const serviceColorMap = useMemo(() => {
    const services = [...new Set(spans.map(s => s.service_name))]
    const map = new Map<string, string>()
    services.forEach((svc, i) => map.set(svc, SERVICE_COLORS[i % SERVICE_COLORS.length] ?? SERVICE_COLORS[0]))
    return map
  }, [spans])

  // Build service group labels — first occurrence of each service in the flat list
  const serviceGroups = useMemo(() => {
    const groups: { service: string; startIndex: number; count: number }[] = []
    let currentService = ''
    for (let i = 0; i < flatNodes.length; i++) {
      const node = flatNodes[i]
      if (!node) continue
      const svc = node.span.service_name
      if (svc !== currentService) {
        groups.push({ service: svc, startIndex: i, count: 1 })
        currentService = svc
      } else {
        const last = groups[groups.length - 1]
        if (last) last.count++
      }
    }
    return groups
  }, [flatNodes])

  const getBarStyle = useCallback((span: SpanInfo) => {
    const startMs = new Date(span.start_time).getTime()
    const durationMs = span.duration_ms || 0
    const leftPct = ((startMs - minTime) / totalDuration) * 100
    const widthPct = Math.max((durationMs / totalDuration) * 100, 0.5) // minimum 0.5% so bars are visible

    const isError = spanIsError(span)
    const color = isError ? ERROR_COLOR : (serviceColorMap.get(span.service_name) ?? SERVICE_COLORS[0])

    return { left: `${leftPct}%`, width: `${widthPct}%`, backgroundColor: color }
  }, [minTime, totalDuration, serviceColorMap])

  if (spans.length === 0) {
    return (
      <div className="text-center py-8 text-surface-500 text-sm">
        No spans to display.
      </div>
    )
  }

  // Track which service group each span index falls into
  const spanServiceGroupIndex = new Map<number, number>()
  for (let gi = 0; gi < serviceGroups.length; gi++) {
    const g = serviceGroups[gi]
    if (!g) continue
    for (let j = 0; j < g.count; j++) {
      spanServiceGroupIndex.set(g.startIndex + j, gi)
    }
  }

  return (
    <div className="space-y-0">
      {/* Legend */}
      <div className="flex flex-wrap gap-3 mb-4 pb-3 border-b border-surface-200">
        {[...serviceColorMap.entries()].map(([svc, color]) => (
          <div key={svc} className="flex items-center gap-1.5">
            <span className="w-3 h-3 rounded-sm" style={{ backgroundColor: color }} />
            <span className="text-xs text-surface-700">
              {svc}
              {isFrontendService(svc) && (
                <span className={`ml-1 text-[9px] font-semibold ${FRONTEND_MARK.text}`}>(FE)</span>
              )}
            </span>
          </div>
        ))}
        {spans.some(spanIsError) && (
          <div className="flex items-center gap-1.5">
            <span className="w-3 h-3 rounded-sm" style={{ backgroundColor: ERROR_COLOR }} />
            <span className="text-xs text-bad-text">Error</span>
          </div>
        )}
      </div>

      {/* Time axis: text-3, since faint is for decoration and these are readings. No wrap: a
          phone leaves it about 115px, and "12 ms" must not break before its unit. That holds
          three labels, so the quarters are left out there. */}
      <div className="flex justify-between whitespace-nowrap text-[10px] text-text-3 mb-1 pl-[136px] sm:pl-[280px]">
        <span>{formatMs(0)}</span>
        <span className="hidden sm:inline">{formatMs(totalDuration * 0.25)}</span>
        <span>{formatMs(totalDuration * 0.5)}</span>
        <span className="hidden sm:inline">{formatMs(totalDuration * 0.75)}</span>
        <span>{formatMs(totalDuration)}</span>
      </div>

      {/* Spans */}
      <div className="border border-surface-200 rounded-lg overflow-hidden">
        {flatNodes.map((node, nodeIdx) => {
          const { span } = node
          const spanId = span.span_id ?? span.id
          const isHovered = hoveredSpan === spanId
          const isError = spanIsError(span)
          const barStyle = getBarStyle(span)
          const isBoundary = isServiceBoundary(node, flatNodes)
          const isFE = isFrontendService(span.service_name)

          // Show service group label at service boundary
          const groupIdx = spanServiceGroupIndex.get(nodeIdx) ?? -1
          const group = serviceGroups[groupIdx]
          const showGroupLabel = group && nodeIdx === group.startIndex

          return (
            <div key={spanId}>
              {/* Service group separator */}
              {showGroupLabel && nodeIdx > 0 && (
                <div className="flex items-center border-b border-surface-200 bg-surface-50 px-3 py-1">
                  <div className="flex items-center gap-1.5">
                    <span
                      className="w-2.5 h-2.5 rounded-sm"
                      style={{ backgroundColor: serviceColorMap.get(group.service) ?? SERVICE_COLORS[0] }}
                    />
                    <span className="text-[10px] font-semibold text-surface-500 uppercase tracking-wider">
                      {group.service}
                    </span>
                    {isFrontendService(group.service) && (
                      <span className={`text-[8px] font-bold ${FRONTEND_MARK.label} px-1 py-0.5 rounded`}>FE</span>
                    )}
                    <span className="text-[10px] text-surface-400">
                      ({group.count} span{group.count !== 1 ? 's' : ''})
                    </span>
                  </div>
                </div>
              )}

              {/* Span row */}
              <div
                className={`flex items-center border-b border-surface-100 last:border-b-0 transition-colors ${
                  isError
                    ? isHovered
                      ? 'bg-[color-mix(in_srgb,var(--bad-soft)_80%,transparent)]'
                      : 'bg-[color-mix(in_srgb,var(--bad-soft)_40%,transparent)]'
                    : isHovered ? 'bg-surface-50' : 'bg-surface'
                } ${isBoundary && !showGroupLabel ? 'border-t border-t-surface-200' : ''}`}
                onMouseEnter={() => setHoveredSpan(spanId)}
                onMouseLeave={() => setHoveredSpan(null)}
              >
                {/* Label column: narrower on a phone, with a smaller step in per level, so the bars have room beside it */}
                <div
                  className="w-[136px] sm:w-[280px] shrink-0 px-3 py-2 border-r border-surface-200 overflow-hidden [--step:6px] sm:[--step:16px]"
                  style={{ paddingLeft: `calc(12px + ${node.depth} * var(--step))` }}
                >
                  <div className="flex items-center gap-1.5 min-w-0">
                    {node.depth > 0 && (
                      <span className="text-surface-300 text-xs shrink-0">&#x2514;</span>
                    )}
                    <span
                      className={`w-2 h-2 rounded-full shrink-0 ${isError ? 'ring-1 ring-[color-mix(in_srgb,var(--bad)_45%,transparent)]' : ''}`}
                      style={{
                        backgroundColor: isError
                          ? ERROR_COLOR
                          : (serviceColorMap.get(span.service_name) ?? SERVICE_COLORS[0]),
                      }}
                    />
                    {isFE && (
                      <span className={`text-[8px] font-bold ${FRONTEND_MARK.label} px-0.5 rounded shrink-0`}>FE</span>
                    )}
                    <span className={`text-xs truncate ${isError ? 'text-bad-text font-medium' : 'text-surface-700'}`}>
                      {span.operation_name || span.service_name}
                    </span>
                  </div>
                  {/* The span's service and kind: text-3, which reads on an error row in both themes */}
                  <p className="text-[10px] text-text-3 truncate mt-0.5" style={{ paddingLeft: node.depth > 0 ? '22px' : '14px' }}>
                    {span.service_name} {span.span_kind ? `(${span.span_kind})` : ''}
                  </p>
                </div>

                {/* Bar column */}
                <div className="flex-1 relative h-10 px-2">
                  <div
                    className={`absolute top-1/2 -translate-y-1/2 rounded-sm h-5 min-w-[2px] transition-opacity ${
                      isError ? 'ring-1 ring-[color-mix(in_srgb,var(--bad)_60%,transparent)]' : ''
                    }`}
                    style={{
                      ...barStyle,
                      opacity: isHovered ? 1 : 0.85,
                    }}
                  >
                    <span className="absolute left-full ml-1 top-1/2 -translate-y-1/2 text-[10px] text-surface-600 whitespace-nowrap">
                      {formatMs(span.duration_ms)}
                    </span>
                  </div>

                  {/* Tooltip: the tip tokens, dark on light and light on dark */}
                  {isHovered && (
                    <div className="absolute z-50 left-1/2 -translate-x-1/2 bottom-full mb-1 bg-[var(--tip)] text-[var(--tip-text)] text-[11px] rounded-md px-3 py-2 shadow-lg whitespace-nowrap pointer-events-none">
                      <div className="font-medium mb-1">{span.operation_name || 'Unknown'}</div>
                      <div>Service: {span.service_name}</div>
                      <div>Duration: {formatMs(span.duration_ms)}</div>
                      {span.span_kind && <div>Kind: {span.span_kind}</div>}
                      <div>Status: {isError ? 'ERROR' : 'OK'}</div>
                      {span.parent_span_id && <div>Parent: {span.parent_span_id.slice(0, 12)}...</div>}
                      {span.attributes && typeof span.attributes === 'object' && Object.keys(span.attributes).length > 0 && (
                        <div className="mt-1 pt-1 border-t border-surface-600">
                          {Object.entries(span.attributes).slice(0, 5).map(([k, v]) => (
                            <div key={k}>{k}: {String(v)}</div>
                          ))}
                        </div>
                      )}
                    </div>
                  )}
                </div>
              </div>
            </div>
          )
        })}
      </div>
    </div>
  )
}
