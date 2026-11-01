import { Link } from 'react-router-dom'
import { RefreshCw } from 'lucide-react'
import dayjs from 'dayjs'
import relativeTime from 'dayjs/plugin/relativeTime'
import { AgentThoughtParticles } from './AgentThoughtParticles'
import { getAgentColor } from './agentColors'
import { useAgentLoopPhase } from '../../hooks/useAgentLoopPhase'
import { Button } from '@/ui/Button'

dayjs.extend(relativeTime)

export interface AgentHeaderProps {
  agentId: string
  agentName: string
  description: string
  status: 'running' | 'stopped' | 'error' | 'idle'
  lastHeartbeat: string | null
  onStart: () => void
  onStop: () => void
  onRefresh: () => void
  isRefreshing: boolean
  agentColor?: string
  loopPhase?: 'observe' | 'reason' | 'decide' | 'act' | 'idle'
  className?: string
}

const STATUS_CONFIG: Record<string, { dot: string; label: string }> = {
  running: { dot: 'bg-green-500 animate-pulse', label: 'Running' },
  stopped: { dot: 'bg-[var(--color-text-tertiary)]', label: 'Stopped' },
  error: { dot: 'bg-red-500', label: 'Error' },
  idle: { dot: 'bg-amber-500', label: 'Idle' },
}

export function AgentHeader({
  agentId,
  agentName,
  description,
  status,
  lastHeartbeat,
  onStart,
  onStop,
  onRefresh,
  isRefreshing,
  agentColor,
  loopPhase,
  className = '',
}: AgentHeaderProps) {
  const cfg = STATUS_CONFIG[status] || STATUS_CONFIG.stopped
  const isRunningOrIdle = status === 'running' || status === 'idle'

  const effectiveColor = agentColor ?? getAgentColor(agentId)
  const autoPhase = useAgentLoopPhase(status)
  const effectivePhase = loopPhase ?? autoPhase

  return (
    <div className={`flex flex-col gap-1 sm:flex-row sm:items-center sm:justify-between px-6 py-4 border-b border-[var(--color-border-primary)] ${className}`}>
      <div className="flex flex-col gap-1 flex-1">
        <nav aria-label="Breadcrumb">
          <ol className="flex items-center gap-1.5 text-sm">
            <li>
              <Link to="/" className="text-primary-600 hover:text-primary-700 font-medium">
                Agents
              </Link>
            </li>
            <li aria-hidden="true" className="text-[var(--color-text-tertiary)]">/</li>
            <li className="text-[var(--color-text-primary)] font-medium">{agentName}</li>
          </ol>
        </nav>
        <p className="text-sm text-[var(--color-text-secondary)]">{description}</p>
        <div className="flex items-center gap-2 mt-1">
          <span className={`w-2 h-2 rounded-full ${cfg!.dot}`} aria-hidden="true" />
          <span className="text-xs text-[var(--color-text-secondary)]">{cfg!.label}</span>
          <span className="text-xs text-[var(--color-text-tertiary)]">
            {lastHeartbeat ? `Updated ${dayjs().to(dayjs(lastHeartbeat))}` : 'Never run'}
          </span>
        </div>
      </div>

      {status === 'running' && (
        <AgentThoughtParticles
          color={effectiveColor}
          phase={effectivePhase}
          width={160}
          height={100}
          className="hidden lg:block"
        />
      )}

      <div className="flex items-center gap-2 mt-2 sm:mt-0">
        {isRunningOrIdle ? (
          <Button bare write
            onClick={onStop}
            aria-label="Stop agent"
            className="inline-flex items-center gap-2 px-4 py-2 text-sm font-medium rounded-md border border-red-200 text-red-700 hover:bg-red-50 transition-colors"
          >
            Stop Agent
          </Button>
        ) : (
          <Button bare write
            onClick={onStart}
            aria-label="Start agent"
            className="inline-flex items-center gap-2 px-4 py-2 text-sm font-medium rounded-md bg-primary-600 text-white hover:bg-primary-700 transition-colors"
          >
            Start Agent
          </Button>
        )}
        <button
          onClick={onRefresh}
          aria-label="Refresh agent data"
          className="p-2 rounded-md hover:bg-[var(--color-bg-tertiary)] transition-colors"
        >
          <RefreshCw className={`w-4 h-4 text-[var(--color-text-secondary)] ${isRefreshing ? 'animate-spin' : ''}`} />
        </button>
      </div>
    </div>
  )
}

export function AgentHeaderSkeleton() {
  return (
    <div className="flex flex-col gap-1 sm:flex-row sm:items-center sm:justify-between px-6 py-4 border-b border-[var(--color-border-primary)] animate-pulse">
      <div className="flex flex-col gap-2">
        <div className="h-4 w-40 rounded bg-[var(--color-bg-tertiary)]" />
        <div className="h-3 w-64 rounded bg-[var(--color-bg-tertiary)]" />
        <div className="h-3 w-32 rounded bg-[var(--color-bg-tertiary)]" />
      </div>
      <div className="flex items-center gap-2 mt-2 sm:mt-0">
        <div className="h-9 w-24 rounded-md bg-[var(--color-bg-tertiary)]" />
        <div className="h-9 w-9 rounded-md bg-[var(--color-bg-tertiary)]" />
      </div>
    </div>
  )
}
