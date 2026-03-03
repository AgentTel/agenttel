interface Props {
  label: string
  value: string | number
  subtitle?: string
  color?: string
  trend?: 'up' | 'down' | 'flat'
  trendLabel?: string
}

const trendIcons = {
  up: '\u2191',
  down: '\u2193',
  flat: '\u2192',
}

const trendColors = {
  up: 'text-red-400',
  down: 'text-green-400',
  flat: 'text-gray-500',
}

export default function MetricCard({ label, value, subtitle, color, trend, trendLabel }: Props) {
  return (
    <div className="bg-surface-800 rounded-lg border border-white/[0.06] p-4">
      <p className="text-sm text-gray-400">{label}</p>
      <div className="flex items-baseline gap-2 mt-1">
        <p className={`text-2xl font-semibold ${color ?? 'text-white'}`}>{value}</p>
        {trend && (
          <span className={`text-sm ${trendColors[trend]}`}>
            {trendIcons[trend]} {trendLabel}
          </span>
        )}
      </div>
      {subtitle && <p className="text-xs text-gray-500 mt-1">{subtitle}</p>}
    </div>
  )
}
