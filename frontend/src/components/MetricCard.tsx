import { TrendingUp, TrendingDown, Minus } from 'lucide-react'

export interface MetricCardProps {
  label: string
  value: string | number
  subtitle?: string
  color?: string
  trend?: 'up' | 'down' | 'flat'
  trendLabel?: string
  trendDirection?: 'up-is-good' | 'up-is-bad'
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

export function MetricCard({ label, value, subtitle, color, trend, trendLabel, trendDirection = 'up-is-bad', accent }: MetricCardProps) {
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
      {subtitle && <p className="text-xs text-surface-500 mt-1">{subtitle}</p>}
    </div>
  )
}
