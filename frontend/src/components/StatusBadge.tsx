const variants = {
  // Agent status
  running: 'bg-green-500/15 text-green-400 border-green-500/20',
  idle: 'bg-yellow-500/15 text-yellow-400 border-yellow-500/20',
  stopped: 'bg-gray-500/15 text-gray-400 border-gray-500/20',
  error: 'bg-red-500/15 text-red-400 border-red-500/20',

  // Severity
  critical: 'bg-red-500/15 text-red-400 border-red-500/20',
  high: 'bg-orange-500/15 text-orange-400 border-orange-500/20',
  medium: 'bg-yellow-500/15 text-yellow-400 border-yellow-500/20',
  low: 'bg-blue-500/15 text-blue-400 border-blue-500/20',

  // Approval / SLO
  pending: 'bg-yellow-500/15 text-yellow-400 border-yellow-500/20',
  approved: 'bg-green-500/15 text-green-400 border-green-500/20',
  rejected: 'bg-red-500/15 text-red-400 border-red-500/20',

  // Incident status
  active: 'bg-red-500/15 text-red-400 border-red-500/20',
  mitigated: 'bg-yellow-500/15 text-yellow-400 border-yellow-500/20',
  resolved: 'bg-green-500/15 text-green-400 border-green-500/20',

  // Health
  healthy: 'bg-green-500/15 text-green-400 border-green-500/20',
  warning: 'bg-yellow-500/15 text-yellow-400 border-yellow-500/20',
  degraded: 'bg-red-500/15 text-red-400 border-red-500/20',
  unknown: 'bg-gray-500/15 text-gray-400 border-gray-500/20',

  // Generic
  info: 'bg-blue-500/15 text-blue-400 border-blue-500/20',
  success: 'bg-green-500/15 text-green-400 border-green-500/20',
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
        <span className={`text-${size === 'sm' ? 'xs' : 'sm'} text-gray-300`}>{text}</span>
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
