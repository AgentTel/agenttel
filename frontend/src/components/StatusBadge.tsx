/*
 * The badge's colours are design tokens (tokens.css), so dark mode follows: a soft fill,
 * its text and an edge, and the dot for dot mode. Orange (high) has no token: it mixes
 * warn and bad, the two states a high severity sits between. Violet (latency) is the
 * --fe violet, a kind rather than a state.
 */
const OK = {
  badge: 'bg-ok-soft text-ok-text border-[color-mix(in_srgb,var(--ok)_30%,transparent)]',
  dot: 'bg-ok-text',
}
const WARN = {
  badge: 'bg-warn-soft text-warn-text border-[color-mix(in_srgb,var(--warn)_30%,transparent)]',
  dot: 'bg-warn-text',
}
const BAD = {
  badge: 'bg-bad-soft text-bad-text border-[color-mix(in_srgb,var(--bad)_30%,transparent)]',
  dot: 'bg-bad-text',
}
const ORANGE = {
  badge:
    'bg-[color-mix(in_srgb,var(--warn-soft)_50%,var(--bad-soft))] text-[color-mix(in_srgb,var(--warn-text)_50%,var(--bad-text))] border-[color-mix(in_srgb,var(--warn)_15%,var(--bad)_15%)]',
  dot: 'bg-[color-mix(in_srgb,var(--warn-text)_50%,var(--bad-text))]',
}
const INFO = {
  badge: 'bg-accent-soft text-accent-text border-[color-mix(in_srgb,var(--accent)_30%,transparent)]',
  dot: 'bg-accent-text',
}
const VIOLET = {
  badge: 'bg-fe-soft text-fe-text border-[color-mix(in_srgb,var(--fe)_20%,transparent)]',
  dot: 'bg-fe-text',
}
const NEUTRAL = {
  badge: 'bg-surface-100 text-surface-600 border-surface-200',
  dot: 'bg-surface-600',
}

const variants = {
  // Agent status
  running: OK,
  idle: WARN,
  stopped: NEUTRAL,
  error: BAD,

  // Severity
  critical: BAD,
  high: ORANGE,
  medium: WARN,
  low: INFO,

  // Approval / SLO
  pending: WARN,
  approved: OK,
  rejected: BAD,

  // Incident status
  active: BAD,
  mitigated: WARN,
  resolved: OK,

  // Health
  healthy: OK,
  warning: WARN,
  degraded: BAD,
  unknown: NEUTRAL,

  // One status for SLOs and services, served by the API (platform/slo/status.py)
  at_risk: { badge: 'bg-warn-soft text-warn-text border-warn-soft', dot: 'bg-warn-text' },
  breached: { badge: 'bg-bad-soft text-bad-text border-bad-soft', dot: 'bg-bad-text' },
  stale: NEUTRAL,
  warming_up: NEUTRAL,
  no_data: NEUTRAL,
  no_slo: NEUTRAL,

  // Generic
  info: INFO,
  success: OK,

  // Service tiers
  background: NEUTRAL,
  standard: INFO,

  // SLO types
  availability: OK,
  latency: VIOLET,
} as const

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
  stale: 'Out of date',
  warming_up: 'Warming up',
  no_data: 'No data',
  no_slo: 'No SLO',
}

export function StatusBadge({ variant, label, dot = false, size = 'sm' }: StatusBadgeProps) {
  const tone = variants[variant as Variant] ?? variants.unknown
  const text = label ?? STATUS_LABELS[variant] ?? variant

  if (dot) {
    return (
      <span className="inline-flex items-center gap-1.5" aria-label={`Status: ${variant}`}>
        <span className={`w-2 h-2 rounded-full ${tone.dot}`} aria-hidden="true" />
        <span className={`${sizeClasses[size].text} text-surface-700`}>{text}</span>
      </span>
    )
  }

  return (
    <span
      className={`
        inline-flex items-center border rounded-md font-medium
        ${sizeClasses[size].badge}
        ${tone.badge}
      `}
      aria-label={`Status: ${variant}`}
    >
      {text}
    </span>
  )
}
