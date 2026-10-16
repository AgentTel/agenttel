import { type ReactNode } from 'react'
import { Link, useNavigate } from 'react-router-dom'
import { motion } from 'motion/react'
import { ArrowRight, AlertCircle } from 'lucide-react'
import { AgentCardHeader } from './AgentCardHeader'
import { AgentCardSparkline } from './AgentCardSparkline'
import { cn } from '../../lib/utils'
import { formatRelativeTime } from '../../lib/format'
import { getAgentMeta } from '../../agents/meta'

export interface AgentCardProps {
  agentId: string
  agentName: string
  agentShortName: string
  icon: React.ComponentType<{ className?: string }>
  status: 'running' | 'idle' | 'error' | 'stopped' | 'learning'
  detailPath: string
  sparklineData?: number[]
  sparklineColor?: string
  latestAction?: string
  latestActionTime?: string
  alertText?: string | null
  cardState?: 'normal' | 'alert' | 'combat' | 'learning'
  learningProgress?: number
  agentType?: string
  children: ReactNode
}

const borderStyles: Record<string, string> = {
  normal: '',
  alert: 'border-l-4 border-l-[var(--color-severity-warning)]',
  combat: 'border-l-4 border-l-[var(--color-severity-critical)] combat-pulse',
  learning: 'border-l-4 border-l-[var(--color-severity-info)]',
}

export function AgentCard({
  agentName,
  agentShortName,
  icon,
  status,
  detailPath,
  sparklineData,
  sparklineColor,
  latestAction,
  latestActionTime,
  alertText,
  cardState = 'normal',
  learningProgress,
  agentType,
  children,
}: AgentCardProps) {
  const navigate = useNavigate()

  const learningText = agentType
    ? getAgentMeta(agentType)?.learningText ?? 'Learning in progress...'
    : 'Learning in progress...'

  return (
    <motion.div layout initial={{ opacity: 0, y: 8 }} animate={{ opacity: 1, y: 0 }} transition={{ duration: 0.2 }}>
      <div
        role="article"
        aria-label={`${agentName} - ${status}`}
        onClick={() => navigate(detailPath)}
        className={cn(
          'bg-[var(--color-card-bg)] rounded-xl border border-[var(--color-card-border)] p-4 cursor-pointer',
          'hover:border-[var(--color-border-secondary)] transition-colors duration-150',
          borderStyles[cardState],
        )}
      >
        {/* Header: icon + name + status pill */}
        <AgentCardHeader icon={icon} name={agentName} status={status} color={sparklineColor ?? '#71717a'} />

        {/* Agent-specific key visual — replaced by learning progress when learning */}
        <div className="mt-3">
          {status === 'learning' ? (
            <div className="space-y-1.5">
              <p className="text-xs text-[var(--color-severity-info)] font-medium">{learningText}</p>
              <div className="h-1.5 rounded-full bg-[var(--color-border-primary)] overflow-hidden">
                {learningProgress != null ? (
                  <div
                    className="h-full bg-[var(--color-severity-info)] rounded-full transition-all duration-300"
                    style={{ width: `${learningProgress}%` }}
                  />
                ) : (
                  <div className="h-full bg-[var(--color-severity-info)] rounded-full animate-pulse" style={{ width: '100%' }} />
                )}
              </div>
            </div>
          ) : children}
        </div>

        {/* Latest action */}
        {latestAction && (
          <div className="mt-3 flex items-baseline justify-between gap-2 text-xs text-[var(--color-text-tertiary)]">
            <span className="truncate">
              Latest: {latestAction}
            </span>
            {latestActionTime && (
              <span className="shrink-0">{formatRelativeTime(latestActionTime)}</span>
            )}
          </div>
        )}

        {/* Alert line */}
        {alertText && (
          <div className="mt-2 flex items-center gap-1.5 text-xs text-[var(--color-severity-warning)]">
            <AlertCircle className="w-3.5 h-3.5 shrink-0" />
            <span>{alertText}</span>
          </div>
        )}

        {/* Sparkline — hidden at tablet (lg), visible at desktop (xl) */}
        {sparklineData && sparklineData.length > 0 && (
          <div className="hidden xl:block">
            <AgentCardSparkline data={sparklineData} color={sparklineColor} />
          </div>
        )}

        {/* Footer link */}
        <Link
          to={detailPath}
          onClick={(e) => e.stopPropagation()}
          className="mt-3 flex items-center gap-1 text-xs font-medium text-[var(--color-text-secondary)] hover:text-[var(--color-text-primary)] transition-colors no-underline"
        >
          <span>View {agentShortName}</span>
          <ArrowRight className="w-3.5 h-3.5" />
        </Link>
      </div>
    </motion.div>
  )
}
