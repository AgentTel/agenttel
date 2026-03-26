import { StatusBadge } from './StatusBadge'
import { useTheme } from '../contexts/ThemeContext'

interface ServiceNode {
  name: string
  tier: string
  dependencies?: string[]
}

export interface DependencyGraphProps {
  services: ServiceNode[]
}

const tierOrder: Record<string, number> = {
  critical: 0,
  high: 1,
  medium: 2,
  low: 3,
}

export function DependencyGraph({ services }: DependencyGraphProps) {
  const { resolvedTheme } = useTheme()
  const isDark = resolvedTheme === 'dark'
  const edgeColor = isDark ? '#6b7280' : '#6b7280'
  const boxFill = isDark ? '#1e2130' : '#ffffff'
  const boxStroke = isDark ? '#363b50' : '#e2e8f0'

  if (services.length === 0) return null

  // Sort services by tier for layout
  const sorted = [...services].sort(
    (a, b) => (tierOrder[a.tier] ?? 99) - (tierOrder[b.tier] ?? 99)
  )

  // Build a name-to-index map for positioning
  const nameIndex = new Map<string, number>()
  sorted.forEach((svc, i) => {
    nameIndex.set(svc.name, i)
  })

  // Compute positions: lay out in a horizontal row with even spacing
  const boxW = 160
  const boxH = 52
  const gapX = 40
  const padX = 20
  const padY = 40
  const totalW = sorted.length * boxW + (sorted.length - 1) * gapX + padX * 2
  const svgH = boxH + padY * 2 + 40 // extra space for curved arrows

  const getBoxCenter = (idx: number) => ({
    x: padX + idx * (boxW + gapX) + boxW / 2,
    y: padY + boxH / 2,
  })

  // Collect edges
  const edges: { from: number; to: number }[] = []
  sorted.forEach((svc, i) => {
    svc.dependencies?.forEach(dep => {
      const j = nameIndex.get(dep)
      if (j !== undefined) {
        edges.push({ from: i, to: j })
      }
    })
  })

  return (
    <div className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-4 overflow-x-auto">
      <p className="text-xs text-surface-500 mb-3 uppercase tracking-wider font-medium">Service Dependency Map</p>
      <svg
        width={totalW}
        height={svgH}
        className="min-w-full"
        style={{ minWidth: totalW }}
      >
        <defs>
          <marker
            id="arrowhead"
            markerWidth="8"
            markerHeight="6"
            refX="8"
            refY="3"
            orient="auto"
          >
            <polygon points="0 0, 8 3, 0 6" fill={edgeColor} />
          </marker>
        </defs>

        {/* Edges */}
        {edges.map(({ from, to }, idx) => {
          const src = getBoxCenter(from)
          const dst = getBoxCenter(to)
          // Draw a curved path: arc above the boxes
          const midX = (src.x + dst.x) / 2
          const dist = Math.abs(to - from)
          const curveY = padY - 10 - dist * 8 // further apart = higher arc
          const clampedY = Math.max(8, curveY)

          const srcEdgeY = padY
          const dstEdgeY = padY

          return (
            <path
              key={idx}
              d={`M ${src.x} ${srcEdgeY} Q ${midX} ${clampedY} ${dst.x} ${dstEdgeY}`}
              fill="none"
              stroke={edgeColor}
              strokeWidth={1.5}
              strokeDasharray="4 3"
              markerEnd="url(#arrowhead)"
            />
          )
        })}

        {/* Service boxes */}
        {sorted.map((svc, i) => {
          const x = padX + i * (boxW + gapX)
          const y = padY
          const tierVariant = svc.tier === 'critical' ? 'critical' : 'info'

          return (
            <g key={svc.name}>
              <rect
                x={x}
                y={y}
                width={boxW}
                height={boxH}
                rx={8}
                fill={boxFill}
                stroke={boxStroke}
                strokeWidth={1}
              />
              <foreignObject x={x} y={y} width={boxW} height={boxH}>
                <div className="flex flex-col items-center justify-center h-full px-2">
                  <span className="text-sm font-medium text-surface-800 truncate max-w-full">
                    {svc.name}
                  </span>
                  <div className="mt-1">
                    <StatusBadge variant={tierVariant} label={svc.tier} size="sm" />
                  </div>
                </div>
              </foreignObject>
            </g>
          )
        })}
      </svg>
    </div>
  )
}
