import { useState } from 'react'
import { Link } from 'react-router-dom'
import { Bot, X, AlertTriangle } from 'lucide-react'
import { AgentMarkdown } from './AgentMarkdown'
import { formatRelativeTime } from '../lib/format'

export interface AgentInsightCardProps {
  agentId: string
  agentName: string
  agentStatus: 'running' | 'idle' | 'stopped' | 'error'
  summary: string
  severity?: 'info' | 'warning' | 'critical'
  timestamp?: string
  className?: string
  actionType?: string
  confidence?: number
  relatedActions?: string[]
  onDismiss?: () => void
  onViewReasoning?: () => void
}

const statusDotColors: Record<string, string> = {
  running: 'bg-green-500',
  idle: 'bg-amber-500',
  stopped: 'bg-surface-400',
  error: 'bg-red-500',
}

const severityStyles: Record<string, string> = {
  info: 'bg-surface-50 border-surface-100',
  warning: 'bg-amber-50/50 dark:bg-amber-900/20 border-amber-200 dark:border-amber-800',
  critical: 'bg-red-50/50 dark:bg-red-900/20 border-red-200 dark:border-red-800',
}

export function AgentInsightCard({
  agentId,
  agentName,
  agentStatus,
  summary,
  severity = 'info',
  timestamp,
  className = '',
  confidence,
  onDismiss,
  onViewReasoning,
}: AgentInsightCardProps) {
  const [dismissed, setDismissed] = useState(false)

  // Don't render for stopped agents, dismissed cards, or empty summary
  if (agentStatus === 'stopped' || dismissed || !summary) return null

  const cardStyle = severityStyles[severity] ?? severityStyles.info

  // Stale indicator: insight older than 1 hour
  const isStale = timestamp ? (Date.now() - new Date(timestamp).getTime()) > 3600_000 : false

  function handleDismiss() {
    setDismissed(true)
    onDismiss?.()
  }

  return (
    <div className={`rounded-lg border p-3 ${cardStyle} ${isStale ? 'opacity-60' : ''} ${className} relative`}>
      {/* Dismiss button */}
      {onDismiss && (
        <button
          onClick={handleDismiss}
          className="absolute top-2 right-2 p-1 rounded hover:bg-surface-200/50 transition-colors"
          aria-label="Dismiss insight"
        >
          <X className="w-3.5 h-3.5 text-surface-400" />
        </button>
      )}

      {/* Header */}
      <div className="flex items-center justify-between mb-2">
        <div className="flex items-center gap-1.5 min-w-0">
          <Bot className="w-4 h-4 text-surface-500 shrink-0" />
          <span className="text-sm font-medium text-surface-800 truncate">
            {agentName}
          </span>
        </div>
        <div className="flex items-center gap-1.5 shrink-0">
          {agentStatus === 'error' && (
            <span className="flex items-center gap-1 text-xs text-amber-600">
              <AlertTriangle className="w-3 h-3" />
              Agent experiencing errors
            </span>
          )}
          <span
            className={`w-2 h-2 rounded-full ${statusDotColors[agentStatus] ?? 'bg-surface-400'} ${
              agentStatus === 'running' ? 'animate-pulse' : ''
            }`}
          />
          <span className="text-xs text-surface-500 capitalize">{agentStatus}</span>
        </div>
      </div>

      {/* Body */}
      <div className="line-clamp-4">
        <AgentMarkdown className="text-sm text-surface-700">{summary}</AgentMarkdown>
      </div>

      {/* Confidence bar */}
      {confidence != null && (
        <div className="mt-2">
          <div className="flex items-center justify-between text-xs text-surface-500 mb-0.5">
            <span>Confidence</span>
            <span>{(confidence * 100).toFixed(0)}%</span>
          </div>
          <div className="h-1.5 rounded-full bg-surface-200 overflow-hidden">
            <div
              className="h-full rounded-full bg-primary-500 transition-all"
              style={{ width: `${Math.min(confidence * 100, 100)}%` }}
            />
          </div>
        </div>
      )}

      {/* Footer */}
      <div className="flex items-center justify-between mt-2">
        <div className="flex items-center gap-3">
          {timestamp && (
            <span className="text-xs text-surface-400">{formatRelativeTime(timestamp)}</span>
          )}
          {onViewReasoning && (
            <button
              onClick={onViewReasoning}
              className="text-xs text-primary-600 hover:text-primary-800 transition-colors"
            >
              See agent&apos;s reasoning
            </button>
          )}
        </div>
        <Link
          to={`/agents/${agentId}`}
          className="text-xs text-primary-600 hover:text-primary-800 transition-colors ml-auto"
        >
          View Agent Details &rarr;
        </Link>
      </div>
    </div>
  )
}
