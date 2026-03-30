import { Link } from 'react-router-dom'
import { StatusBadge } from '../components/StatusBadge'
import { SmallSpinner } from '../components/Spinner'
import { formatTimestamp } from '../lib/format'

export interface AgentHeaderProps {
  agentId: string
  agentName: string
  description: string
  status: string
  themeColor?: string
  lastRun?: string | null
  loopIntervalSeconds?: number
  onStart: () => void
  onStop: () => void
  isStarting?: boolean
  isStopping?: boolean
}

export function AgentHeader({
  agentName,
  description,
  status,
  themeColor,
  lastRun,
  loopIntervalSeconds,
  onStart,
  onStop,
  isStarting = false,
  isStopping = false,
}: AgentHeaderProps) {
  const isRunning = status === 'running'
  const gradientStyle = themeColor
    ? { background: `linear-gradient(to right, ${themeColor}08, var(--color-card-bg, #ffffff))` }
    : undefined

  return (
    <>
      {/* Breadcrumb */}
      <nav className="flex items-center gap-1.5 text-sm" aria-label="Breadcrumb">
        <Link to="/" className="text-primary-600 hover:text-primary-700 font-medium">
          Agents
        </Link>
        <span className="text-surface-400">/</span>
        <span className="text-surface-700">{agentName}</span>
      </nav>

      {/* Header card */}
      <div
        className="bg-[var(--color-card-bg,#ffffff)] rounded-lg border border-surface-200 shadow-card p-6"
        style={gradientStyle}
      >
        <div className="flex flex-col sm:flex-row sm:items-start sm:justify-between gap-4">
          <div>
            <div className="flex items-center gap-3 mb-1">
              <h1 className="text-xl font-semibold text-surface-900">{agentName}</h1>
              <StatusBadge variant={status} />
            </div>
            <p className="text-sm text-surface-600">{description}</p>
            {lastRun && (
              <p className="text-xs text-surface-500 mt-1">
                Last run: {formatTimestamp(lastRun)}
                {loopIntervalSeconds != null && <> &middot; Loop interval: {loopIntervalSeconds}s</>}
              </p>
            )}
          </div>
          <div className="flex items-center gap-2 shrink-0">
            {isRunning ? (
              <button
                onClick={onStop}
                disabled={isStopping}
                className="inline-flex items-center gap-2 px-4 py-2 text-sm font-medium rounded-md border border-red-200 text-red-700 bg-red-50 hover:bg-red-100 disabled:opacity-50 disabled:cursor-not-allowed transition-all duration-200"
              >
                {isStopping && <SmallSpinner />}
                {isStopping ? 'Stopping...' : 'Stop Agent'}
              </button>
            ) : (
              <button
                onClick={onStart}
                disabled={isStarting}
                className="inline-flex items-center gap-2 px-4 py-2 text-sm font-medium rounded-md bg-primary-600 text-white hover:bg-primary-700 disabled:opacity-50 disabled:cursor-not-allowed transition-all duration-200"
              >
                {isStarting && <SmallSpinner />}
                {isStarting ? 'Starting...' : 'Start Agent'}
              </button>
            )}
          </div>
        </div>
      </div>
    </>
  )
}
