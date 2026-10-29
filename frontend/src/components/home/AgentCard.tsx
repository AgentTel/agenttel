import { type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { AlertCircle, ArrowRight } from 'lucide-react'
import { cn } from '../../lib/utils'
import { formatWhen } from '../../lib/format'
import { getAgentMeta } from '../../agents/meta'

export interface AgentCardProps {
  agentId: string
  agentName: string
  agentShortName: string
  icon: React.ComponentType<{ className?: string }>
  status: 'running' | 'idle' | 'error' | 'stopped' | 'learning'
  detailPath: string
  /** Kept for the cards that still pass it; Home no longer draws a sparkline (A18). */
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

const STATUS: Record<AgentCardProps['status'], { label: string; dot: string }> = {
  running: { label: 'Running', dot: 'bg-ok' },
  learning: { label: 'Learning', dot: 'bg-accent' },
  idle: { label: 'Idle', dot: 'bg-text-3' },
  stopped: { label: 'Stopped', dot: 'bg-text-3' },
  error: { label: 'Error', dot: 'bg-bad' },
}

const EDGE: Record<NonNullable<AgentCardProps['cardState']>, string> = {
  normal: '',
  learning: '',
  alert: 'border-l-[3px] border-l-warn',
  combat: 'border-l-[3px] border-l-bad',
}

/**
 * An agent on Home (mock 1, A3/A18): what it's doing or will do in a sentence, its
 * latest action, and a link to its page. No zeros, no empty sparkline: a card with
 * nothing to show yet says what it will do once data arrives.
 */
export function AgentCard({
  agentName,
  icon: Icon,
  status,
  detailPath,
  latestAction,
  latestActionTime,
  alertText,
  cardState = 'normal',
  learningProgress,
  agentType,
  children,
}: AgentCardProps) {
  const s = STATUS[status] ?? STATUS.idle
  const learningText = (agentType && getAgentMeta(agentType)?.learningText) || 'Learning from the traffic so far…'

  return (
    <section aria-label={agentName} className={cn('rounded-token border border-line bg-surface px-4 py-3.5 text-[13px]', EDGE[cardState])}>
      <div className="flex items-center gap-2">
        <Icon className="h-4 w-4 flex-none text-text-2" aria-hidden="true" />
        <h3 className="min-w-0 truncate text-sm font-semibold text-text">{agentName}</h3>
        <span className="ml-auto inline-flex flex-none items-center gap-1.5 text-xs text-text-3">
          <span aria-hidden="true" className={cn('h-2 w-2 rounded-full', s.dot)} />
          {s.label}
        </span>
      </div>

      <div className="mt-2.5">
        {status === 'learning' ? (
          <div className="space-y-1.5">
            <p className="text-text-2">{learningText}</p>
            {learningProgress != null && (
              <div
                role="progressbar"
                aria-label="Learning"
                aria-valuemin={0}
                aria-valuemax={100}
                aria-valuenow={Math.round(learningProgress)}
                className="h-1.5 overflow-hidden rounded-full bg-surface-2"
              >
                <div className="h-full rounded-full bg-accent" style={{ width: `${learningProgress}%` }} />
              </div>
            )}
          </div>
        ) : (
          children
        )}
      </div>

      {alertText && (
        <p className="mt-2.5 flex items-center gap-1.5 text-xs font-medium text-warn-text">
          <AlertCircle className="h-3.5 w-3.5 flex-none" aria-hidden="true" />
          {alertText}
        </p>
      )}

      {latestAction && (
        <p className="mt-3 flex gap-2 border-t border-line pt-2 text-[12.5px] text-text-2">
          {latestActionTime && <time dateTime={latestActionTime} className="flex-none tabular-nums text-text">{formatWhen(latestActionTime)}</time>}
          <span className="min-w-0">{latestAction}</span>
        </p>
      )}

      <Link
        to={detailPath}
        className="mt-3 inline-flex items-center gap-1 text-[13px] text-accent-text hover:underline focus-visible:outline focus-visible:outline-2 focus-visible:outline-offset-2 focus-visible:outline-accent"
      >
        Open {agentName}
        <ArrowRight className="h-3.5 w-3.5" aria-hidden="true" />
      </Link>
    </section>
  )
}
