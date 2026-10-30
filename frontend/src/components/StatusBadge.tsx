const variants = {
  // Agent status
  running: 'bg-green-50 text-green-700 border-green-200',
  idle: 'bg-amber-50 text-amber-700 border-amber-200',
  stopped: 'bg-surface-100 text-surface-600 border-surface-200',
  error: 'bg-red-50 text-red-700 border-red-200',

  // Severity
  critical: 'bg-red-50 text-red-700 border-red-200',
  high: 'bg-orange-50 text-orange-700 border-orange-200',
  medium: 'bg-amber-50 text-amber-700 border-amber-200',
  low: 'bg-blue-50 text-blue-700 border-blue-200',

  // Approval / SLO
  pending: 'bg-amber-50 text-amber-700 border-amber-200',
  approved: 'bg-green-50 text-green-700 border-green-200',
  rejected: 'bg-red-50 text-red-700 border-red-200',

  // Incident status
  active: 'bg-red-50 text-red-700 border-red-200',
  mitigated: 'bg-amber-50 text-amber-700 border-amber-200',
  resolved: 'bg-green-50 text-green-700 border-green-200',

  // Health
  healthy: 'bg-green-50 text-green-700 border-green-200',
  warning: 'bg-amber-50 text-amber-700 border-amber-200',
  degraded: 'bg-red-50 text-red-700 border-red-200',
  unknown: 'bg-surface-100 text-surface-600 border-surface-200',

  // One status for SLOs and services, served by the API (platform/slo/status.py),
  // in the design tokens (tokens.css) so dark mode follows
  at_risk: 'bg-warn-soft text-warn-text border-warn-soft',
  breached: 'bg-bad-soft text-bad-text border-bad-soft',
  stale: 'bg-surface-100 text-surface-600 border-surface-200',
  warming_up: 'bg-surface-100 text-surface-600 border-surface-200',
  no_data: 'bg-surface-100 text-surface-600 border-surface-200',
  no_slo: 'bg-surface-100 text-surface-600 border-surface-200',

  // Generic
  info: 'bg-blue-50 text-blue-700 border-blue-200',
  success: 'bg-green-50 text-green-700 border-green-200',

  // Service tiers
  background: 'bg-surface-100 text-surface-600 border-surface-200',
  standard: 'bg-blue-50 text-blue-700 border-blue-200',

  // SLO types
  availability: 'bg-emerald-50 text-emerald-700 border-emerald-200',
  latency: 'bg-violet-50 text-violet-700 border-violet-200',
} as const

const dotColorMap: Record<string, string> = {
  'text-green-700': 'bg-green-700',
  'text-amber-700': 'bg-amber-700',
  'text-surface-600': 'bg-surface-600',
  'text-red-700': 'bg-red-700',
  'text-orange-700': 'bg-orange-700',
  'text-blue-700': 'bg-blue-700',
  'text-emerald-700': 'bg-emerald-700',
  'text-violet-700': 'bg-violet-700',
}

const sizeClasses = {
  sm: { badge: 'px-2 py-0.5 text-xs', text: 'text-xs' },
  md: { badge: 'px-2.5 py-1 text-sm', text: 'text-sm' },
} as const

type Variant = keyof typeof variants

export interface StatusBadgeProps {
  variant: Variant | string
  label?: string
  dot?: boolean
  size?: 'sm' | 'md'
}

const STATUS_LABELS: Record<string, string> = {
  at_risk: 'At risk',
  breached: 'Breached',
  stale: 'Not measured',
  warming_up: 'Warming up',
  no_data: 'No data',
  no_slo: 'No SLO',
}

export function StatusBadge({ variant, label, dot = false, size = 'sm' }: StatusBadgeProps) {
  const classes = variants[variant as Variant] ?? variants.unknown
  const text = label ?? STATUS_LABELS[variant] ?? variant

  if (dot) {
    const textClass = classes.split(' ').find(c => c.startsWith('text-')) ?? 'text-surface-600'
    const dotColor = dotColorMap[textClass] ?? 'bg-surface-400'
    return (
      <span className="inline-flex items-center gap-1.5" aria-label={`Status: ${variant}`}>
        <span className={`w-2 h-2 rounded-full ${dotColor}`} aria-hidden="true" />
        <span className={`${sizeClasses[size].text} text-surface-700`}>{text}</span>
      </span>
    )
  }

  return (
    <span
      className={`
        inline-flex items-center border rounded-md font-medium
        ${sizeClasses[size].badge}
        ${classes}
      `}
      aria-label={`Status: ${variant}`}
    >
      {text}
    </span>
  )
}
