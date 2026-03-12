import { useState, useMemo, useCallback } from 'react'
import type { SpanInfo } from '../api/client'

interface Props {
  spans: SpanInfo[]
}

/** Color palette for service names — cycles through distinguishable hues. */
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
]

const ERROR_COLOR = '#ef4444'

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

function formatDuration(ms: number): string {
  if (ms < 1) return '<1ms'
  if (ms < 1000) return `${ms.toFixed(0)}ms`
  return `${(ms / 1000).toFixed(2)}s`
}

export default function WaterfallChart({ spans }: Props) {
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
    services.forEach((svc, i) => map.set(svc, SERVICE_COLORS[i % SERVICE_COLORS.length] ?? '#3b82f6'))
    return map
  }, [spans])

  const getBarStyle = useCallback((span: SpanInfo) => {
    const startMs = new Date(span.start_time).getTime()
    const durationMs = span.duration_ms || 0
    const leftPct = ((startMs - minTime) / totalDuration) * 100
    const widthPct = Math.max((durationMs / totalDuration) * 100, 0.5) // minimum 0.5% so bars are visible

    const isError = span.status_code === 2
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

  return (
    <div className="space-y-0">
      {/* Legend */}
      <div className="flex flex-wrap gap-3 mb-4 pb-3 border-b border-surface-200">
        {[...serviceColorMap.entries()].map(([svc, color]) => (
          <div key={svc} className="flex items-center gap-1.5">
            <span className="w-3 h-3 rounded-sm" style={{ backgroundColor: color }} />
            <span className="text-xs text-surface-700">{svc}</span>
          </div>
        ))}
        {spans.some(s => s.status_code === 2) && (
          <div className="flex items-center gap-1.5">
            <span className="w-3 h-3 rounded-sm" style={{ backgroundColor: ERROR_COLOR }} />
            <span className="text-xs text-red-700">Error</span>
          </div>
        )}
      </div>

      {/* Time axis */}
      <div className="flex justify-between text-[10px] text-surface-400 mb-1 pl-[280px]">
        <span>0ms</span>
        <span>{formatDuration(totalDuration * 0.25)}</span>
        <span>{formatDuration(totalDuration * 0.5)}</span>
        <span>{formatDuration(totalDuration * 0.75)}</span>
        <span>{formatDuration(totalDuration)}</span>
      </div>

      {/* Spans */}
      <div className="border border-surface-200 rounded-lg overflow-hidden">
        {flatNodes.map((node) => {
          const { span } = node
          const spanId = span.span_id ?? span.id
          const isHovered = hoveredSpan === spanId
          const isError = span.status_code === 2
          const barStyle = getBarStyle(span)

          return (
            <div
              key={spanId}
              className={`flex items-center border-b border-surface-100 last:border-b-0 transition-colors ${
                isHovered ? 'bg-surface-50' : 'bg-white'
              }`}
              onMouseEnter={() => setHoveredSpan(spanId)}
              onMouseLeave={() => setHoveredSpan(null)}
            >
              {/* Label column */}
              <div
                className="w-[280px] shrink-0 px-3 py-2 border-r border-surface-200 overflow-hidden"
                style={{ paddingLeft: `${12 + node.depth * 16}px` }}
              >
                <div className="flex items-center gap-1.5 min-w-0">
                  {node.depth > 0 && (
                    <span className="text-surface-300 text-xs shrink-0">&#x2514;</span>
                  )}
                  <span
                    className="w-2 h-2 rounded-full shrink-0"
                    style={{
                      backgroundColor: isError
                        ? ERROR_COLOR
                        : (serviceColorMap.get(span.service_name) ?? SERVICE_COLORS[0]),
                    }}
                  />
                  <span className={`text-xs truncate ${isError ? 'text-red-700 font-medium' : 'text-surface-700'}`}>
                    {span.operation_name || span.service_name}
                  </span>
                </div>
                <p className="text-[10px] text-surface-400 truncate mt-0.5" style={{ paddingLeft: node.depth > 0 ? '22px' : '14px' }}>
                  {span.service_name} {span.span_kind ? `(${span.span_kind})` : ''}
                </p>
              </div>

              {/* Bar column */}
              <div className="flex-1 relative h-10 px-2">
                <div
                  className="absolute top-1/2 -translate-y-1/2 rounded-sm h-5 min-w-[2px] transition-opacity"
                  style={{
                    ...barStyle,
                    opacity: isHovered ? 1 : 0.85,
                  }}
                >
                  <span className="absolute left-full ml-1 top-1/2 -translate-y-1/2 text-[10px] text-surface-600 whitespace-nowrap">
                    {formatDuration(span.duration_ms || 0)}
                  </span>
                </div>

                {/* Tooltip */}
                {isHovered && (
                  <div className="absolute z-50 left-1/2 -translate-x-1/2 bottom-full mb-1 bg-surface-800 text-white text-[11px] rounded-md px-3 py-2 shadow-lg whitespace-nowrap pointer-events-none">
                    <div className="font-medium mb-1">{span.operation_name || 'Unknown'}</div>
                    <div>Service: {span.service_name}</div>
                    <div>Duration: {formatDuration(span.duration_ms || 0)}</div>
                    {span.span_kind && <div>Kind: {span.span_kind}</div>}
                    <div>Status: {isError ? 'ERROR' : 'OK'}</div>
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
          )
        })}
      </div>
    </div>
  )
}
