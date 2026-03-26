import { Link } from 'react-router-dom'
import { Bot } from 'lucide-react'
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
}: AgentInsightCardProps) {
  const cardStyle = severityStyles[severity] ?? severityStyles.info

  return (
    <div className={`rounded-lg border p-3 ${cardStyle} ${className}`}>
      {/* Header */}
      <div className="flex items-center justify-between mb-2">
        <div className="flex items-center gap-1.5 min-w-0">
          <Bot className="w-4 h-4 text-surface-500 shrink-0" />
          <span className="text-sm font-medium text-surface-800 truncate">
            {agentName}
          </span>
        </div>
        <div className="flex items-center gap-1.5 shrink-0">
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

      {/* Footer */}
      <div className="flex items-center justify-between mt-2">
        {timestamp && (
          <span className="text-xs text-surface-400">{formatRelativeTime(timestamp)}</span>
        )}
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
