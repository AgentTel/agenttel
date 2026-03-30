import { Activity, Target, Clock, RefreshCw } from 'lucide-react'
import { formatRelativeTime } from '../lib/format'

export interface AgentMetricCardsProps {
  actionsToday: number
  accuracy: number | null
  lastRun: string | null
  loopInterval: number
}

interface MetricDef {
  label: string
  value: string
  icon: React.ReactNode
  color: string
}

function formatInterval(seconds: number): string {
  if (seconds >= 3600) return `${(seconds / 3600).toFixed(1)}h`
  if (seconds >= 60) return `${Math.round(seconds / 60)}m`
  return `${seconds}s`
}

export function AgentMetricCards({ actionsToday, accuracy, lastRun, loopInterval }: AgentMetricCardsProps) {
  const metrics: MetricDef[] = [
    {
      label: 'Actions Today',
      value: String(actionsToday),
      icon: <Activity className="w-4 h-4" />,
      color: 'text-primary-600',
    },
    {
      label: 'Accuracy',
      value: accuracy !== null ? `${accuracy.toFixed(1)}%` : '--',
      icon: <Target className="w-4 h-4" />,
      color: accuracy !== null && accuracy >= 90 ? 'text-green-600' : accuracy !== null && accuracy >= 70 ? 'text-amber-600' : 'text-surface-500',
    },
    {
      label: 'Last Run',
      value: lastRun ? formatRelativeTime(lastRun) : 'Never',
      icon: <Clock className="w-4 h-4" />,
      color: 'text-surface-700',
    },
    {
      label: 'Loop Interval',
      value: formatInterval(loopInterval),
      icon: <RefreshCw className="w-4 h-4" />,
      color: 'text-surface-700',
    },
  ]

  return (
    <div className="grid grid-cols-2 md:grid-cols-4 gap-4">
      {metrics.map((m) => (
        <div
          key={m.label}
          className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-4"
        >
          <div className="flex items-center gap-2 mb-2">
            <span className="text-surface-400">{m.icon}</span>
            <span className="text-xs font-medium text-surface-500 uppercase tracking-wide">
              {m.label}
            </span>
          </div>
          <p className={`text-2xl font-bold ${m.color}`}>{m.value}</p>
        </div>
      ))}
    </div>
  )
}
