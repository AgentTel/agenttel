import { TrendingUp, TrendingDown, Minus } from 'lucide-react'

/** Structured trend delta for showing change over time below the metric value. */
export interface TrendDelta {
  /** Absolute percentage change (e.g. 2.3 means 2.3%) */
  value: number
  /** Direction of the change */
  direction: 'up' | 'down' | 'flat'
  /** Whether this direction is a positive outcome (green) or negative (red) */
  isPositive: boolean
  /** Human-readable timeframe for comparison (e.g. "1h ago", "24h ago") */
  timeframe?: string
}

export interface MetricCardProps {
  label: string
  value: string | number
  subtitle?: string
  color?: string
  /** Legacy inline trend indicator (rendered next to the value) */
  trend?: 'up' | 'down' | 'flat'
  /** Legacy inline trend label text */
  trendLabel?: string
  /** Legacy: whether up is good or bad for color coding */
  trendDirection?: 'up-is-good' | 'up-is-bad'
  /** Structured trend delta rendered as a secondary line below the metric value */
  trendDelta?: TrendDelta
  accent?: 'blue' | 'green' | 'red' | 'amber' | 'purple'
}

const trendIcons = {
  up: <TrendingUp className="w-3.5 h-3.5" />,
  down: <TrendingDown className="w-3.5 h-3.5" />,
  flat: <Minus className="w-3.5 h-3.5" />,
}

const trendColorsUpIsBad = {
  up: 'text-red-700',
  down: 'text-green-700',
  flat: 'text-surface-500',
}

const trendColorsUpIsGood = {
  up: 'text-green-700',
  down: 'text-red-700',
  flat: 'text-surface-500',
}

const accentStyles = {
  blue: 'border-l-primary-500 bg-primary-50/40',
  green: 'border-l-green-500 bg-green-50/40',
  red: 'border-l-red-500 bg-red-50/40',
  amber: 'border-l-amber-500 bg-amber-50/40',
  purple: 'border-l-purple-500 bg-purple-50/40',
}

const DELTA_ARROWS: Record<TrendDelta['direction'], string> = {
  up: '\u2191',
  down: '\u2193',
  flat: '\u2192',
}

function formatDelta(delta: TrendDelta): string {
  const arrow = DELTA_ARROWS[delta.direction]
  const pct = delta.value === 0 ? 'No change' : `${arrow} ${delta.value.toFixed(1)}%`
  const suffix = delta.timeframe ? ` from ${delta.timeframe}` : ''
  return `${pct}${suffix}`
}

function deltaColorClass(delta: TrendDelta): string {
  if (delta.direction === 'flat' || delta.value === 0) return 'text-[var(--color-trend-flat,#6b7280)]'
  if (delta.isPositive) return 'text-[var(--color-trend-positive,#15803d)]'
  return 'text-[var(--color-trend-negative,#b91c1c)]'
}

export function MetricCard({ label, value, subtitle, color, trend, trendLabel, trendDirection = 'up-is-bad', trendDelta, accent }: MetricCardProps) {
  const trendColors = trendDirection === 'up-is-good' ? trendColorsUpIsGood : trendColorsUpIsBad
  return (
    <div className={`rounded-lg border shadow-card p-4 border-l-4 ${accent ? accentStyles[accent] : 'bg-[var(--color-card-bg,#ffffff)] border-surface-200 border-l-surface-200'}`}>
      <p className="text-xs font-medium text-surface-500 uppercase tracking-wide">{label}</p>
      <div className="flex items-baseline gap-2 mt-1.5">
        <p className={`text-2xl font-bold ${color ?? 'text-surface-900'}`}>{value}</p>
        {trend && (
          <span className={`flex items-center gap-1 text-sm ${trendColors[trend]}`}>
            {trendIcons[trend]} {trendLabel}
          </span>
        )}
      </div>
      {trendDelta && (
        <p className={`text-xs font-medium mt-1 ${deltaColorClass(trendDelta)}`}>
          {formatDelta(trendDelta)}
        </p>
      )}
      {subtitle && !trendDelta && <p className="text-xs text-surface-500 mt-1">{subtitle}</p>}
    </div>
  )
}
