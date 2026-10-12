import { Activity, Target, Clock, Timer } from 'lucide-react'
import { motion } from 'motion/react'
import dayjs from 'dayjs'
import relativeTime from 'dayjs/plugin/relativeTime'
import { usePrefersReducedMotion } from '../../hooks/usePrefersReducedMotion'
import type { LucideIcon } from 'lucide-react'

dayjs.extend(relativeTime)

export interface AgentMetricCardsProps {
  actionsToday: number
  // Execution-success rate (renamed from accuracyPercent in #66) — measures
  // whether act() returned without raising. Liveness signal, not decision
  // quality. Null when sample size is 0.
  executionSuccessPercent: number | null
  lastRun: string | null
  loopIntervalSeconds: number
  className?: string
}

interface MetricCardData {
  label: string
  value: string
  icon: LucideIcon
  trend?: 'up' | 'down' | 'neutral'
  trendValue?: string
}

function formatInterval(seconds: number): string {
  if (seconds >= 60) {
    const m = Math.round(seconds / 60)
    return `${seconds}s (${m}m)`
  }
  return `${seconds}s`
}

export function AgentMetricCards({
  actionsToday,
  executionSuccessPercent,
  lastRun,
  loopIntervalSeconds,
  className = '',
}: AgentMetricCardsProps) {
  const prefersReduced = usePrefersReducedMotion()

  const metrics: MetricCardData[] = [
    {
      label: 'Actions Today',
      value: String(actionsToday),
      icon: Activity,
    },
    {
      label: 'Exec success',
      value: executionSuccessPercent !== null ? `${executionSuccessPercent.toFixed(1)}%` : '--',
      icon: Target,
    },
    {
      label: 'Last Run',
      value: lastRun ? dayjs().to(dayjs(lastRun)) : 'Never',
      icon: Clock,
    },
    {
      label: 'Loop Interval',
      value: formatInterval(loopIntervalSeconds),
      icon: Timer,
    },
  ]

  return (
    <div className={`grid grid-cols-2 lg:grid-cols-4 gap-4 ${className}`}>
      {metrics.map((m, index) => {
        const Icon = m.icon
        return (
          <motion.div
            key={m.label}
            initial={prefersReduced ? false : { opacity: 0, y: 8 }}
            animate={{ opacity: 1, y: 0 }}
            transition={prefersReduced ? { duration: 0 } : { delay: index * 0.05, duration: 0.3 }}
            className="bg-[var(--color-card-bg)] rounded-xl border border-[var(--color-card-border)] p-4 flex flex-col gap-1"
          >
            <div className="flex items-center gap-2">
              <Icon className="w-4 h-4 text-[var(--color-text-tertiary)]" />
              <span className="text-xs font-medium text-[var(--color-text-tertiary)] uppercase tracking-wide">
                {m.label}
              </span>
            </div>
            <p className="text-2xl font-bold text-[var(--color-text-primary)]">{m.value}</p>
            {m.trend && m.trendValue && (
              <span className={
                m.trend === 'up' ? 'text-xs text-green-600' :
                m.trend === 'down' ? 'text-xs text-red-600' :
                'text-xs text-[var(--color-text-tertiary)]'
              }>
                {m.trendValue}
              </span>
            )}
          </motion.div>
        )
      })}
    </div>
  )
}

export function AgentMetricCardsSkeleton() {
  return (
    <div className="grid grid-cols-2 lg:grid-cols-4 gap-4">
      {[0, 1, 2, 3].map((i) => (
        <div key={i} className="bg-[var(--color-card-bg)] rounded-xl border border-[var(--color-card-border)] p-4 animate-pulse">
          <div className="h-3 w-20 rounded bg-[var(--color-bg-tertiary)] mb-2" />
          <div className="h-8 w-16 rounded bg-[var(--color-bg-tertiary)]" />
        </div>
      ))}
    </div>
  )
}
