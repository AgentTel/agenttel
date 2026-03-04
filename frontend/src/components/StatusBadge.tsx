const variants = {
  // Agent status
  running: 'bg-green-50 text-green-700 border-green-200',
  idle: 'bg-amber-50 text-amber-700 border-amber-200',
  stopped: 'bg-gray-100 text-gray-600 border-gray-200',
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
  unknown: 'bg-gray-100 text-gray-600 border-gray-200',

  // Generic
  info: 'bg-blue-50 text-blue-700 border-blue-200',
  success: 'bg-green-50 text-green-700 border-green-200',

  // Service tiers
  background: 'bg-gray-100 text-gray-600 border-gray-200',
  standard: 'bg-blue-50 text-blue-700 border-blue-200',

  // SLO types
  availability: 'bg-emerald-50 text-emerald-700 border-emerald-200',
  latency: 'bg-violet-50 text-violet-700 border-violet-200',
} as const

type Variant = keyof typeof variants

interface Props {
  variant: Variant | string
  label?: string
  dot?: boolean
  size?: 'sm' | 'md'
}

export default function StatusBadge({ variant, label, dot = false, size = 'sm' }: Props) {
  const classes = variants[variant as Variant] ?? variants.unknown
  const text = label ?? variant

  if (dot) {
    const dotColor = classes.split(' ').find(c => c.startsWith('text-'))?.replace('text-', 'bg-') ?? 'bg-gray-400'
    return (
      <span className="inline-flex items-center gap-1.5">
        <span className={`w-2 h-2 rounded-full ${dotColor}`} />
        <span className={`text-${size === 'sm' ? 'xs' : 'sm'} text-surface-700`}>{text}</span>
      </span>
    )
  }

  return (
    <span className={`
      inline-flex items-center border rounded-md font-medium
      ${size === 'sm' ? 'px-2 py-0.5 text-xs' : 'px-2.5 py-1 text-sm'}
      ${classes}
    `}>
      {text}
    </span>
  )
}
